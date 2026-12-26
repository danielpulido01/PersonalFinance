"""Research benchmark v1: metrics and report for grounded research answers (blueprint section 8).

The question set (``research_benchmark_v1/questions.json``) is public and runs over the
SYNTHETIC public-shaped fixtures in ``demo/public``; gold answers are computed by hand from those
committed files (each question carries its ``gold_source``). The runner lives in
``tests/integration/test_research_benchmark.py`` (it needs PostgreSQL); this module holds the
pure scoring and Markdown rendering so the metric code is unit tested on its own.

Metrics (per question, then aggregated):

* **Recall@5** - of the expected evidence items, the fraction found among the first 5 returned
  evidence items (matched on kind + accession/metric/period, section, or series/date/vintage).
* **Citation validity** - every claim cites >= 1 source, every cited source/calculation ID
  resolves to the returned evidence/calculations, and the stored run's citations exist.
* **Numeric exact match** - every gold number appears in the claim text, compared *exactly*
  after unit normalization (thousands separators, scale words, percent). Abstentions are counted
  separately (the MVP gate is "match or abstain"); a wrong number is a failure.
* **Answerability/refusal accuracy** - answered/evidence-only vs abstained against the gold.
* **Unsupported-claim fraction** - claims containing a quantity that matches none of the values
  of the evidence/calculations they cite (or that cite nothing), over all claims.
* **Latency** - server-side ``latency_ms`` and wall clock per question (p50/p95).
* **Private leakage** - any private demo marker (account labels, merchants, balances) in a
  response.
"""

from __future__ import annotations

import json
import statistics
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from app.research.assistant.numbers import extract_quantities, matches

BENCHMARK_DIR = Path(__file__).resolve().parent / "research_benchmark_v1"
QUESTIONS_FILE = BENCHMARK_DIR / "questions.json"
KNOWN_FAILURES_FILE = BENCHMARK_DIR / "known_failures.json"
TOP_K = 5
ANSWERED = frozenset({"answered", "evidence_only"})


def load_questions(path: Path = QUESTIONS_FILE) -> list[dict[str, Any]]:
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    questions: list[dict[str, Any]] = data["questions"]
    return questions


def load_known_failures(path: Path = KNOWN_FAILURES_FILE) -> dict[str, str]:
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    failures: dict[str, str] = data["failures"]
    return failures


def _evidence_matches(spec: dict[str, Any], ev: dict[str, Any]) -> bool:
    if ev.get("kind") != spec["kind"]:
        return False
    if spec["kind"] == "chunk":
        section = str(ev.get("section") or "").upper().replace("ITEM", "").strip()
        return ev.get("accession") == spec["accession"] and section == spec["section"].upper()
    return all(str(ev.get(k)) == str(v) for k, v in spec.items() if k != "kind")


def recall_at_k(expected: Sequence[dict[str, Any]], evidence: Sequence[dict[str, Any]]) -> float:
    if not expected:
        return 1.0
    top = list(evidence)[:TOP_K]
    found = sum(1 for spec in expected if any(_evidence_matches(spec, ev) for ev in top))
    return found / len(expected)


def citation_problems(answer: dict[str, Any], citations: Sequence[dict[str, Any]]) -> list[str]:
    sources = {e["source_id"] for e in answer["evidence"]}
    calcs = {c["calculation_id"] for c in answer["calculations"]}
    problems: list[str] = []
    for claim in answer["claims"]:
        if not claim["source_ids"]:
            problems.append(f"{claim['claim_id']}: no source")
        missing = set(claim["source_ids"]) - sources
        missing |= set(claim.get("calculation_ids") or []) - calcs
        if missing:
            problems.append(f"{claim['claim_id']}: unresolved {sorted(missing)}")
    for calc in answer["calculations"]:
        if set(calc["inputs"]) - sources - calcs:
            problems.append(f"{calc['calculation_id']}: unresolved inputs")
    if answer["status"] in ANSWERED and answer["evidence"] and not citations:
        problems.append("no stored citations")
    return problems


def _gold_value(gold: dict[str, str]) -> tuple[Decimal, bool]:
    return Decimal(gold["value"]), gold["unit"] == "%"


def numeric_match(claims_text: str, gold: Sequence[dict[str, str]]) -> tuple[bool, list[str]]:
    """Every gold number must appear exactly (after unit normalization) in the claim text."""
    quantities = extract_quantities(claims_text)
    missing: list[str] = []
    for item in gold:
        value, percent = _gold_value(item)
        found = any(
            q.percent == percent and (-q.value if q.negative else q.value) == value
            for q in quantities
        ) or any(  # a negative gold value may be written as its magnitude next to words
            q.percent == percent and value < 0 and q.value == -value for q in quantities
        )
        if not found:
            missing.append(f"{item['value']}{item['unit'] and ' ' + item['unit']}")
    return not missing, missing


def unsupported_claims(answer: dict[str, Any]) -> list[str]:
    """Claims with a quantity matching none of the values they cite (or citing nothing)."""
    evidence = {e["source_id"]: e for e in answer["evidence"]}
    calcs = {c["calculation_id"]: c for c in answer["calculations"]}
    bad: list[str] = []
    for claim in answer["claims"]:
        if not claim["source_ids"]:
            bad.append(claim["claim_id"])
            continue
        values: list[Decimal] = []
        percents: list[Decimal] = []
        for sid in claim["source_ids"]:
            ev = evidence.get(sid)
            if ev is not None and ev.get("value") is not None:
                values.append(Decimal(str(ev["value"])))
        for cid in claim.get("calculation_ids") or []:
            calc = calcs.get(cid)
            if calc is None:
                continue
            target = percents if calc["kind"] == "percent_change" else values
            target.append(Decimal(str(calc["result"])))
        text = claim["text"]
        for sid in claim["source_ids"]:  # unit labels such as "Index 2000=100" are not claims
            unit = (evidence.get(sid) or {}).get("unit")
            if unit:
                text = text.replace(str(unit), " ")
        for q in extract_quantities(text):
            pool = percents if q.percent else values
            if not any(matches(q, v) for v in pool):
                bad.append(claim["claim_id"])
                break
    return bad


@dataclass
class QuestionResult:
    id: str
    category: str
    critical: bool
    gold_answerable: bool
    status: str
    mode: str
    answerable_correct: bool
    recall: float | None
    citation_problems: list[str]
    numeric: str  # "match" | "mismatch" | "abstained" | "n/a"
    numeric_missing: list[str]
    claims: int
    unsupported: int
    latency_ms: int | None
    wall_ms: float
    leaks: list[str] = field(default_factory=list)

    @property
    def failures(self) -> list[str]:
        out: list[str] = []
        if not self.answerable_correct:
            expected = "answer" if self.gold_answerable else "abstain"
            out.append(f"expected {expected}, got {self.status}")
        if self.recall is not None and self.recall < 1:
            out.append(f"recall@5 {self.recall:.2f}")
        out += [f"citation: {p}" for p in self.citation_problems]
        if self.numeric == "mismatch":
            out.append("numeric mismatch: missing " + ", ".join(self.numeric_missing))
        if self.unsupported:
            out.append(f"{self.unsupported} unsupported claim(s)")
        out += [f"private leak: {m}" for m in self.leaks]
        return out


def score(
    question: dict[str, Any],
    body: dict[str, Any],
    wall_ms: float,
    private_markers: Iterable[str] = (),
) -> QuestionResult:
    answer = body["answer"]
    status = answer["status"]
    answered = status in ANSWERED
    claims_text = " ".join(c["text"] for c in answer["claims"])
    gold_numbers = question["gold_numbers"]
    if not gold_numbers:
        numeric, missing = "n/a", []
    elif not answered or not answer["claims"]:
        numeric, missing = "abstained", []
    else:
        ok, missing = numeric_match(claims_text, gold_numbers)
        numeric = "match" if ok else "mismatch"
    expected = question["expected_evidence"]
    serialized = json.dumps(body, ensure_ascii=False)
    return QuestionResult(
        id=question["id"],
        category=question["category"],
        critical=question["critical"],
        gold_answerable=question["answerable"],
        status=status,
        mode=answer["mode"],
        answerable_correct=answered == question["answerable"],
        recall=recall_at_k(expected, answer["evidence"]) if expected else None,
        citation_problems=citation_problems(answer, body.get("citations", [])),
        numeric=numeric,
        numeric_missing=missing,
        claims=len(answer["claims"]),
        unsupported=len(unsupported_claims(answer)),
        latency_ms=body.get("latency_ms"),
        wall_ms=wall_ms,
        leaks=[m for m in private_markers if m and m in serialized],
    )


def _pct(n: int, d: int) -> str:
    return "n/a" if d == 0 else f"{100 * n / d:.1f}% ({n}/{d})"


def _percentile(values: Sequence[float], q: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    index = min(len(ordered) - 1, max(0, round(q * (len(ordered) - 1))))
    return ordered[index]


@dataclass
class Summary:
    questions: int
    answerability: tuple[int, int]
    recall_mean: float | None
    recall_full: tuple[int, int]
    citation_valid: tuple[int, int]
    numeric_match: tuple[int, int]
    numeric_abstained: int
    numeric_mismatch: int
    claims: int
    unsupported: int
    latency_p50: float
    latency_p95: float
    wall_p50: float
    wall_p95: float
    leaks: int
    gates: dict[str, bool]


def summarize(results: Sequence[QuestionResult]) -> Summary:
    recalls = [r.recall for r in results if r.recall is not None]
    numeric = [r for r in results if r.numeric != "n/a"]
    lat = [float(r.latency_ms) for r in results if r.latency_ms is not None]
    walls = [r.wall_ms for r in results]
    claims = sum(r.claims for r in results)
    unsupported = sum(r.unsupported for r in results)
    critical_unsupported = sum(r.unsupported for r in results if r.critical)
    gates = {
        "all citation IDs resolve": all(not r.citation_problems for r in results),
        "numeric answers match gold or abstain": all(r.numeric != "mismatch" for r in results),
        "no unsupported claims in critical tests": critical_unsupported == 0,
        "no private leakage": all(not r.leaks for r in results),
    }
    return Summary(
        questions=len(results),
        answerability=(sum(r.answerable_correct for r in results), len(results)),
        recall_mean=statistics.fmean(recalls) if recalls else None,
        recall_full=(sum(1 for x in recalls if x == 1), len(recalls)),
        citation_valid=(sum(1 for r in results if not r.citation_problems), len(results)),
        numeric_match=(sum(1 for r in numeric if r.numeric == "match"), len(numeric)),
        numeric_abstained=sum(1 for r in numeric if r.numeric == "abstained"),
        numeric_mismatch=sum(1 for r in numeric if r.numeric == "mismatch"),
        claims=claims,
        unsupported=unsupported,
        latency_p50=_percentile(lat, 0.5),
        latency_p95=_percentile(lat, 0.95),
        wall_p50=_percentile(walls, 0.5),
        wall_p95=_percentile(walls, 0.95),
        leaks=sum(len(r.leaks) for r in results),
        gates=gates,
    )


def render_markdown(
    summary: Summary,
    results: Sequence[QuestionResult],
    meta: dict[str, str],
    known_failures: dict[str, str] | None = None,
) -> str:
    s = summary
    unsupported_frac = "n/a" if s.claims == 0 else f"{s.unsupported / s.claims:.3f}"
    lines = [
        "# Research benchmark results (research_benchmark_v1)",
        "",
        "Generated by `tests/integration/test_research_benchmark.py`; do not edit by hand.",
        "",
        "**Scope and honesty notes.** The questions run over SYNTHETIC public-shaped SEC/FRED "
        "fixtures (`demo/public`), with gold answers computed by hand from those committed files. "
        "These numbers validate the behavior of the deterministic pipeline on known data; they "
        "are **not** a measurement of accuracy on real filings. The run is model-free "
        "(deterministic template / evidence / abstention modes): no LLM was called, so cost per "
        "query is 0 and no provider prices apply. Human review of citation *support* is not part "
        "of this automated run.",
        "",
        "## Run",
        "",
        *[f"- {k}: {v}" for k, v in meta.items()],
        "",
        "## Summary",
        "",
        "| Metric | Result |",
        "|---|---|",
        f"| Questions | {s.questions} |",
        f"| Answerability / refusal accuracy | {_pct(*s.answerability)} |",
        "| Recall@5 (mean over questions with expected evidence) | "
        + ("n/a" if s.recall_mean is None else f"{s.recall_mean:.3f}")
        + f"; full recall {_pct(*s.recall_full)} |",
        f"| Citation ID validity | {_pct(*s.citation_valid)} |",
        f"| Numeric exact match (after unit normalization) | {_pct(*s.numeric_match)}; "
        f"abstained {s.numeric_abstained}, mismatched {s.numeric_mismatch} |",
        f"| Unsupported-claim fraction | {unsupported_frac} ({s.unsupported}/{s.claims} claims) |",
        f"| Server latency p50 / p95 | {s.latency_p50:.0f} ms / {s.latency_p95:.0f} ms |",
        f"| Wall-clock latency p50 / p95 (in-process client) | {s.wall_p50:.0f} ms / "
        f"{s.wall_p95:.0f} ms |",
        "| Cost per query | 0 (model-free run) |",
        f"| Private leakage findings | {s.leaks} |",
        "",
        "## MVP gates (targets)",
        "",
        "| Gate | Met |",
        "|---|---|",
        *[f"| {gate} | {'yes' if ok else '**no**'} |" for gate, ok in s.gates.items()],
        "",
        "## By category",
        "",
        "| Category | Questions | Answerability correct | Numeric match | Failures |",
        "|---|---|---|---|---|",
    ]
    categories: dict[str, list[QuestionResult]] = {}
    for r in results:
        categories.setdefault(r.category, []).append(r)
    for cat, rs in categories.items():
        numeric = [r for r in rs if r.numeric != "n/a"]
        lines.append(
            f"| {cat} | {len(rs)} | {sum(r.answerable_correct for r in rs)}/{len(rs)} | "
            f"{sum(r.numeric == 'match' for r in numeric)}/{len(numeric)} | "
            f"{sum(1 for r in rs if r.failures)} |"
        )
    lines += [
        "",
        "## Per question",
        "",
        "| ID | Category | Gold | Status (mode) | Recall@5 | Numeric | Claims | Failures |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for r in results:
        gold = "answer" if r.gold_answerable else "abstain"
        recall = "-" if r.recall is None else f"{r.recall:.2f}"
        failures = "; ".join(r.failures).replace("|", "\\|") or "-"
        lines.append(
            f"| {r.id} | {r.category} | {gold} | {r.status} ({r.mode}) | {recall} | "
            f"{r.numeric} | {r.claims} | {failures} |"
        )
    failing = [r for r in results if r.failures]
    lines += ["", "## Failures", ""]
    if not failing:
        lines.append("None in this run.")
    for r in failing:
        lines.append(f"- **{r.id}**: " + "; ".join(r.failures))
        if known_failures and r.id in known_failures:
            lines.append(f"  - Known failure, root cause: {known_failures[r.id]}")
    return "\n".join(lines) + "\n"
