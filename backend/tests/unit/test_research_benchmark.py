"""Benchmark v1 metric code and gold-answer provenance (no database)."""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

import pytest

from tests.eval.research_benchmark import (
    load_known_failures,
    load_questions,
    numeric_match,
    recall_at_k,
    render_markdown,
    score,
    summarize,
    unsupported_claims,
)
from tests.support.demo import DEMO_PUBLIC

QUESTIONS = load_questions()


def _answer(**kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "status": "answered",
        "mode": "template",
        "claims": [],
        "evidence": [],
        "calculations": [],
    }
    base.update(kw)
    return base


def test_question_set_shape() -> None:
    ids = [q["id"] for q in QUESTIONS]
    assert len(ids) == len(set(ids)) and 25 <= len(ids) <= 40
    categories = {q["category"] for q in QUESTIONS}
    assert categories == {
        "numeric_extraction",
        "multi_period_comparison",
        "filing_citation_retrieval",
        "macro_vintage_missing",
        "unsupported",
        "injection",
    }
    for q in QUESTIONS:
        assert q["gold_source"], q["id"]
        if not q["answerable"]:
            assert not q["gold_numbers"] and not q["expected_evidence"], q["id"]
    assert set(load_known_failures()) <= set(ids)


def _companyfacts() -> list[dict[str, Any]]:
    entries = []
    for path in (DEMO_PUBLIC / "sec").glob("companyfacts_*.json"):
        data = json.loads(path.read_text(encoding="utf-8"))
        for concepts in data["facts"].values():
            for concept in concepts.values():
                for unit_entries in concept["units"].values():
                    entries += unit_entries
    return entries


def test_gold_numbers_come_from_the_committed_fixtures() -> None:
    """Every single-value numeric gold answer is literally present in the replay fixtures."""
    facts = _companyfacts()
    observations: list[tuple[str, str, str, str]] = []
    for path in (DEMO_PUBLIC / "fred").glob("*_observations.json"):
        series = path.name.split("_")[0]
        for o in json.loads(path.read_text(encoding="utf-8"))["observations"]:
            observations.append((series, o["date"], o["realtime_start"], o["value"]))
    checked = 0
    for q in QUESTIONS:
        if len(q["gold_numbers"]) != 1:
            continue
        gold = Decimal(q["gold_numbers"][0]["value"])
        (spec,) = q["expected_evidence"]
        if spec["kind"] == "fact":
            assert any(
                f["end"] == spec["period_end"]
                and f["accn"] == spec.get("accession", f["accn"])
                and Decimal(f["val"]) == gold
                for f in facts
            ), q["id"]
        else:
            key = (spec["series_id"], spec["observation_date"], spec["vintage_date"])
            assert any(o[:3] == key and Decimal(o[3]) == gold for o in observations), q["id"]
        checked += 1
    assert checked >= 8


def test_numeric_match_normalizes_units_exactly() -> None:
    text = "Revenue was 1,150,000,000 USD; it changed by 30,000,000 USD (25.00%)."
    assert numeric_match(text, [{"value": "1150000000", "unit": "USD"}]) == (True, [])
    assert numeric_match(text, [{"value": "25", "unit": "%"}])[0]
    assert numeric_match("It was $1.15 billion.", [{"value": "1150000000", "unit": "USD"}])[0]
    ok, missing = numeric_match(text, [{"value": "1200000000", "unit": "USD"}])
    assert not ok and missing == ["1200000000 USD"]
    assert not numeric_match("changed by 25", [{"value": "25", "unit": "%"}])[0]
    assert numeric_match("SYNGAP was -0.5 (pct)", [{"value": "-0.5", "unit": ""}])[0]


def test_recall_at_5_counts_only_the_top_five() -> None:
    spec = {"kind": "chunk", "accession": "A", "section": "1A"}
    hit = {"kind": "chunk", "accession": "A", "section": "Item 1A"}
    miss = {"kind": "chunk", "accession": "B", "section": "Item 1"}
    assert recall_at_k([spec], [hit]) == 1
    assert recall_at_k([spec], [miss] * 5 + [hit]) == 0
    fact = {"kind": "fact", "metric": "revenue", "period_end": "2023-12-31"}
    assert recall_at_k([fact, spec], [{**fact, "accession": "X"}]) == 0.5


def test_unsupported_claims_detects_numbers_not_in_cited_sources() -> None:
    evidence = [
        {"source_id": "S1", "value": "120000000", "unit": "USD"},
        {"source_id": "S2", "value": "210.0", "unit": "Index 2000=100"},
    ]
    calcs = [{"calculation_id": "K1", "kind": "percent_change", "result": "25.000", "inputs": []}]
    claims = [
        {"claim_id": "c1", "text": "Net income was 120,000,000 USD.", "source_ids": ["S1"]},
        {"claim_id": "c2", "text": "SYNCPI was 210 (Index 2000=100).", "source_ids": ["S2"]},
        {
            "claim_id": "c3",
            "text": "It rose 25.00%.",
            "source_ids": ["S1"],
            "calculation_ids": ["K1"],
        },
        {"claim_id": "c4", "text": "Net income was 999 USD.", "source_ids": ["S1"]},
        {"claim_id": "c5", "text": "Uncited.", "source_ids": []},
    ]
    answer = _answer(claims=claims, evidence=evidence, calculations=calcs)
    assert unsupported_claims(answer) == ["c4", "c5"]


def _question(**kw: Any) -> dict[str, Any]:
    base = {
        "id": "X01",
        "category": "numeric_extraction",
        "critical": True,
        "answerable": True,
        "gold_numbers": [{"value": "120000000", "unit": "USD"}],
        "expected_evidence": [{"kind": "fact", "metric": "net_income", "period_end": "2022"}],
    }
    base.update(kw)
    return base


@pytest.mark.parametrize(
    ("status", "text", "numeric"),
    [
        ("answered", "Net income was 120,000,000 USD.", "match"),
        ("answered", "Net income was 130,000,000 USD.", "mismatch"),
        ("abstained", "", "abstained"),
    ],
)
def test_score_and_summary(status: str, text: str, numeric: str) -> None:
    ev = {"source_id": "S1", "kind": "fact", "metric": "net_income", "period_end": "2022"}
    ev["value"] = "120000000"
    claims = [{"claim_id": "c1", "text": text, "source_ids": ["S1"]}] if text else []
    body = {
        "answer": _answer(status=status, claims=claims, evidence=[ev]),
        "citations": [{"source_id": "S1"}],
        "latency_ms": 7,
    }
    result = score(_question(), body, 12.5, private_markers=["Demo dollar card"])
    assert result.numeric == numeric
    assert result.answerable_correct is (status == "answered")
    summary = summarize([result])
    assert summary.gates["numeric answers match gold or abstain"] is (numeric != "mismatch")
    assert summary.gates["no private leakage"]
    md = render_markdown(summary, [result], {"Mode": "model-free"}, {"X01": "known"})
    assert "| X01 |" in md and "model-free" in md


def test_private_markers_are_reported_as_leaks() -> None:
    body = {
        "answer": _answer(status="abstained", mode="abstention"),
        "citations": [],
        "latency_ms": 1,
        "echo": "Demo dollar card",
    }
    result = score(
        _question(answerable=False, gold_numbers=[], expected_evidence=[]),
        body,
        1,
        ["Demo dollar card"],
    )
    assert result.leaks == ["Demo dollar card"]
    assert not summarize([result]).gates["no private leakage"]
