"""The committed SYNTHETIC demo dataset is reproducible, labeled and internally consistent."""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from pathlib import Path

import httpx2
import pytest

from app.demo.generator import (
    DEFAULT_SEED,
    broker_closing_cash,
    broker_positions,
    build,
    generate,
)
from app.research.replay import ReplayConfigError, ReplayTransport, load_entries
from tests.support.demo import DEMO_DATA, DEMO_PUBLIC


def test_generator_is_deterministic_and_matches_committed_files(tmp_path: Path) -> None:
    files_a, manifest_a = build(DEFAULT_SEED)
    files_b, manifest_b = build(DEFAULT_SEED)
    assert files_a == files_b and manifest_a == manifest_b
    generate(tmp_path)
    for path in sorted(tmp_path.iterdir()):
        assert path.read_bytes() == (DEMO_DATA / path.name).read_bytes(), path.name
    other, _ = build(DEFAULT_SEED + 1)
    assert other["bank_crc_checking_2026q1.csv"] != files_a["bank_crc_checking_2026q1.csv"]


def test_every_file_is_labeled_synthetic_and_hashed() -> None:
    manifest = json.loads((DEMO_DATA / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["synthetic"] is True
    for name, meta in manifest["files"].items():
        data = (DEMO_DATA / name).read_bytes()
        assert hashlib.sha256(data).hexdigest() == meta["sha256"], name
        if not name.endswith(".xlsx"):
            assert b"SYNTHETIC" in data.upper() or b"SYNTH" in data or b"DEMO" in data, name


def test_broker_statement_is_internally_consistent() -> None:
    positions = broker_positions()
    assert {s: q for s, (q, _b) in positions.items()} == {
        "SYNA": Decimal(15),
        "SYNB": Decimal(30),
        "SYNC": Decimal(10),
    }
    # FIFO: 5 of 20 SYNA sold; basis of the 15 left = 15 * (2000 + 1) / 20.
    assert positions["SYNA"][1] == Decimal("1500.75")
    assert broker_closing_cash() == Decimal("1641.10")


def test_public_replay_manifest_resolves_and_never_uses_the_network() -> None:
    entries = load_entries(DEMO_PUBLIC)
    assert entries and all(e.path.is_relative_to(DEMO_PUBLIC.resolve()) for e in entries)
    transport = ReplayTransport(DEMO_PUBLIC)
    with httpx2.Client(transport=transport) as client:
        hit = client.get(
            "https://api.stlouisfed.org/fred/series/observations",
            params={"series_id": "SYNCPI", "api_key": "synthetic", "file_type": "json"},
        )
        assert hit.status_code == 200 and hit.json()["observations"]
        miss = client.get("https://data.sec.gov/submissions/CIK0000000001.json")
        assert miss.status_code == 404
    assert len(transport.requests) == 2


def test_replay_rejects_paths_outside_its_directory(tmp_path: Path) -> None:
    (tmp_path / "manifest.json").write_text(
        json.dumps({"responses": [{"url": "https://x.invalid/a", "file": "../secret.txt"}]}),
        encoding="utf-8",
    )
    (tmp_path.parent / "secret.txt").write_text("synthetic", encoding="utf-8")
    with pytest.raises(ReplayConfigError):
        load_entries(tmp_path)
    with pytest.raises(ReplayConfigError):
        load_entries(tmp_path / "missing")


def test_ci_runs_the_eval_and_e2e_jobs() -> None:
    import yaml

    ci = yaml.safe_load((DEMO_DATA.parents[1] / ".github" / "workflows" / "ci.yml").read_text())
    jobs = ci["jobs"]
    eval_runs = " ".join(str(s.get("run", "")) for s in jobs["eval"]["steps"])
    assert "generate_demo.py --check" in eval_runs and "test_research_benchmark.py" in eval_runs
    e2e_runs = " ".join(str(s.get("run", "")) for s in jobs["e2e"]["steps"])
    assert "scripts/e2e_stack.sh" in e2e_runs and "playwright install" in e2e_runs
