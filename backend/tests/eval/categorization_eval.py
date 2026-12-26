"""Categorization baseline evaluation on a SYNTHETIC labeled set (blueprint section 8).

Run from ``backend/``::

    python -m uv run python -m tests.eval.categorization_eval [--json out.json]

The labeled set is generated deterministically (fixed seed) from generic, fictional merchant
templates; nothing here comes from real statements. It validates the *behavior* of the
deterministic engine (user rules + built-in keywords) and the metric code. It is **not**
evidence of real-world accuracy: no accuracy claims can be made until reviewed real labels
exist (they never leave the owner's machine).

Leakage control mirrors the blueprint: duplicate (description, account) items are removed
before splitting; the split is by time (earlier window = "train", used only by the majority
baseline; later window = test); a slice of merchants appears only in the test window
("unseen merchants") and is reported separately.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from app.intelligence.categorization.engine import (
    Features,
    KeywordSpec,
    RuleSpec,
    suggest,
)
from app.intelligence.categorization.evaluation import Metrics, evaluate, majority_baseline
from app.intelligence.categorization.seed import DEFAULT_KEYWORDS, category_paths

SEED = 20261226
LABEL = "SYNTHETIC BENCHMARK - validates behavior only, not real-world accuracy"
SPLIT_DATE = date(2026, 4, 1)

#: Category path -> fictional merchant templates. ``{n}`` becomes a store/reference number
#: (dropped by normalization). Templates flagged unseen appear only after the split date.
TEMPLATES: dict[str, tuple[tuple[str, bool], ...]] = {
    "Living/Groceries": (
        ("SYNTHETIC GROCERY #{n}", False),
        ("POS COMPRA SUPERMERCADO DEMO {n}", False),
        ("FRESH MARKET FICTIONAL", False),  # user rule
        ("MERCADO IMAGINARIO {n}", True),  # unseen, no keyword: should go to review
    ),
    "Living/Dining": (
        ("DEMO CAFE {n}", False),
        ("SYNTHETIC RESTAURANT", False),
        ("PIZZERIA FICTICIA", True),
    ),
    "Living/Transport": (("CITY TAXI {n}", False), ("FUEL STOP DEMO {n}", False)),
    "Living/Subscriptions": (("DEMO STREAMING SERVICE", False),),
    "Living/Travel": (("FICTIONAL AIRLINE", False), ("DEMO HOTEL {n}", True)),
    "Income/Salary": (("PAYROLL SYNTHETIC EMPLOYER", False),),
    "Fees/Bank fees": (("MONTHLY FEE", False), ("COMISION TRANSFERENCIA {n}", False)),
    "Transfers/Card payment": (("PAYMENT - THANK YOU", False),),
}
ACCOUNT_SUBTYPE = "credit_card"


@dataclass(frozen=True)
class Item:
    booked: date
    description: str
    amount: Decimal
    label: str
    unseen: bool


def _ids() -> dict[str, uuid.UUID]:
    """Deterministic synthetic category ids keyed by ``Root/Child`` path."""
    out: dict[str, uuid.UUID] = {}
    for name, _group, parent in category_paths():
        path = f"{parent}/{name}" if parent else name
        out[path] = uuid.uuid5(uuid.NAMESPACE_URL, f"synthetic-category:{path}")
    return out


def generate(seed: int = SEED, n: int = 600) -> list[Item]:
    rng = random.Random(seed)  # noqa: S311 - synthetic data, not security
    start = date(2026, 1, 1)
    pool = [(label, t, unseen) for label, ts in TEMPLATES.items() for t, unseen in ts]
    items: list[Item] = []
    while len(items) < n:
        label, template, unseen = rng.choice(pool)
        offset = rng.randrange(90, 180) if unseen else rng.randrange(0, 180)
        desc = template.replace("{n}", str(rng.randrange(1, 9999)))
        sign = Decimal(1) if label.startswith(("Income", "Transfers")) else Decimal(-1)
        amount = sign * Decimal(rng.randrange(100, 50000)) / 100
        items.append(Item(start + timedelta(days=offset), desc, amount, label, unseen))
    return items


def dedupe(items: Sequence[Item]) -> list[Item]:
    seen: set[tuple[str, date, Decimal]] = set()
    out = []
    for item in items:
        key = (item.description, item.booked, item.amount)
        if key not in seen:
            seen.add(key)
            out.append(item)
    return out


def synthetic_rules(ids: dict[str, uuid.UUID]) -> list[RuleSpec]:
    return [
        RuleSpec(
            id=uuid.uuid5(uuid.NAMESPACE_URL, "synthetic-rule:fresh-market"),
            name="Synthetic fresh market",
            category_id=ids["Living/Groceries"],
            priority=10,
            version=1,
            keywords=("FRESH MARKET",),
            account_subtype=ACCOUNT_SUBTYPE,
        )
    ]


def run(seed: int = SEED) -> dict[str, Any]:
    ids = _ids()
    names = {v: k for k, v in ids.items()}
    keywords = [KeywordSpec(phrase, ids[path]) for phrase, path in DEFAULT_KEYWORDS]
    rules = synthetic_rules(ids)
    items = dedupe(generate(seed))
    train = [i for i in items if i.booked < SPLIT_DATE]
    test = [i for i in items if i.booked >= SPLIT_DATE]

    def predict(item: Item) -> str | None:
        s = suggest(Features.of(item.description, ACCOUNT_SUBTYPE, item.amount), rules, keywords)
        return names[s.category_id] if s else None

    gold = [i.label for i in test]
    engine = evaluate(gold, [predict(i) for i in test])
    baseline = evaluate(gold, majority_baseline([i.label for i in train], len(test)))
    unseen = [i for i in test if i.unseen]
    unseen_m = evaluate([i.label for i in unseen], [predict(i) for i in unseen])
    manifest = hashlib.sha256(
        json.dumps([(i.booked.isoformat(), i.description, i.label) for i in items]).encode()
    ).hexdigest()
    return {
        "label": LABEL,
        "seed": seed,
        "split": {"by": "time", "split_date": SPLIT_DATE.isoformat()},
        "split_manifest_sha256": manifest,
        "counts": {"total": len(items), "train": len(train), "test": len(test)},
        "engine": _metrics_json(engine),
        "majority_baseline": _metrics_json(baseline),
        "unseen_merchants": _metrics_json(unseen_m),
        "limitations": [
            "Synthetic templates only; behaviour check, not an accuracy estimate.",
            "Deterministic rules have no calibrated confidence; calibration not reported.",
            "Real reviewed labels are required before any accuracy claim.",
        ],
    }


def _num(value: Decimal | None) -> str | None:
    return str(value) if value is not None else None


def _metrics_json(m: Metrics) -> dict[str, Any]:
    return {
        "n": m.n,
        "macro_f1": _num(m.macro_f1),
        "accuracy": _num(m.accuracy),
        "coverage": _num(m.coverage),
        "review_rate": _num(m.review_rate),
        "per_category": [
            {
                "label": s.label,
                "support": s.support,
                "precision": _num(s.precision),
                "recall": _num(s.recall),
                "f1": _num(s.f1),
            }
            for s in m.per_category
        ],
    }


def render(report: dict[str, Any]) -> str:
    lines = [f"# Categorization baseline - {report['label']}", ""]
    c = report["counts"]
    lines.append(
        f"Items: {c['total']} (train {c['train']}, test {c['test']}); seed {report['seed']}"
    )
    lines.append("")
    lines.append("| model | macro F1 | coverage | review rate |")
    lines.append("|---|---|---|---|")
    for key in ("engine", "majority_baseline", "unseen_merchants"):
        m = report[key]
        lines.append(f"| {key} | {m['macro_f1']} | {m['coverage']} | {m['review_rate']} |")
    lines.append("")
    lines.append("| category | support | precision | recall |")
    lines.append("|---|---|---|---|")
    for s in report["engine"]["per_category"]:
        lines.append(f"| {s['label']} | {s['support']} | {s['precision']} | {s['recall']} |")
    lines.append("")
    lines.extend(f"- {x}" for x in report["limitations"])
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", type=Path, help="Also write the report as JSON here.")
    args = parser.parse_args(argv)
    report = run()
    print(render(report))  # noqa: T201 - CLI output
    if args.json:
        args.json.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
