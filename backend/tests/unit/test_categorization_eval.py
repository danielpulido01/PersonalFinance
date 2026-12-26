"""The synthetic categorization benchmark runs, is labelled synthetic and beats majority."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from tests.eval import categorization_eval


def test_report_is_labelled_synthetic_and_deterministic() -> None:
    a = categorization_eval.run()
    b = categorization_eval.run()
    assert a == b
    assert "SYNTHETIC" in a["label"]
    assert any("not an accuracy estimate" in x for x in a["limitations"])
    engine, majority = a["engine"], a["majority_baseline"]
    assert Decimal(engine["macro_f1"]) > Decimal(majority["macro_f1"])
    # Unknown merchants go to review instead of being force-labelled.
    assert Decimal(a["unseen_merchants"]["review_rate"]) > 0
    assert Decimal(engine["coverage"]) + Decimal(engine["review_rate"]) == 1
    assert a["counts"]["train"] + a["counts"]["test"] == a["counts"]["total"]


def test_cli_writes_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "report.json"
    assert categorization_eval.main(["--json", str(out)]) == 0
    assert "SYNTHETIC BENCHMARK" in capsys.readouterr().out
    assert json.loads(out.read_text(encoding="utf-8"))["seed"] == categorization_eval.SEED
