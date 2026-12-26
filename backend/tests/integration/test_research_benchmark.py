"""Run research_benchmark_v1 against the real API (model-free) and enforce the MVP gates.

The synthetic demo (private files + offline public SEC/FRED replay) is loaded through the API,
then every benchmark question is asked via ``POST /research/ask``. All metrics are computed and
rendered; failures are reported, not hidden. Only the MVP *gates* fail the test: all citation IDs
resolve, numeric answers match gold or abstain, no unsupported claims in critical questions and
no private leakage.

Set ``WI_EVAL_RESULTS=<path>`` (e.g. ``../docs/evaluation/results.md``) to write the report;
otherwise it goes to a temporary directory.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.demo.ingest import ensure_session, ingest_demo
from tests.eval.research_benchmark import (
    QUESTIONS_FILE,
    QuestionResult,
    load_known_failures,
    load_questions,
    render_markdown,
    score,
    summarize,
)
from tests.support.demo import (
    DEMO_DATA,
    PASSWORD,
    demo_client,
    demo_settings,
    wipe_owner,
    wipe_research,
)
from tests.support.imports import drain

pytestmark = pytest.mark.integration

V1 = "/api/v1"


def _private_markers() -> list[str]:
    manifest: dict[str, Any] = json.loads((DEMO_DATA / "manifest.json").read_text("utf-8"))
    markers = [
        "Demo colon checking",
        "Demo dollar checking",
        "Demo dollar card",
        "SYNTH0042",
        "NOMINA EMPRESA FICTICIA",
        "TRANSFERENCIA A CORREDOR SINTETICO",
        "TXN-DEMO-",
    ]
    for key in ("crc_checking_closing", "usd_checking_closing", "broker_closing_cash"):
        value = manifest["expected"][key]
        markers += [value, f"{float(value):,.2f}"]
    return markers


@pytest.fixture
def api(
    demo_postgres_url: str, tmp_path: Path, demo_session_factory: sessionmaker[Session]
) -> Iterator[tuple[TestClient, Settings]]:
    settings = demo_settings(demo_postgres_url, tmp_path)
    wipe_owner(demo_session_factory)
    wipe_research(demo_session_factory)
    with demo_client(settings) as client:
        ensure_session(client, username="demo", password=PASSWORD, workspace_name="Synthetic demo")
        yield client, settings
    wipe_owner(demo_session_factory)
    wipe_research(demo_session_factory)


def test_research_benchmark_v1(
    api: tuple[TestClient, Settings], demo_session_factory: sessionmaker[Session], tmp_path: Path
) -> None:
    client, settings = api
    report = ingest_demo(client, DEMO_DATA, run_jobs=lambda: drain(demo_session_factory, settings))
    research = {k: v for k, v in report.outcomes().items() if k.startswith("research:")}
    assert research and set(research.values()) <= {"synced", "indexed"}, research

    markers = _private_markers()
    results: list[QuestionResult] = []
    retrieval_versions: set[str] = set()
    for question in load_questions():
        started = time.perf_counter()
        response = client.post(
            f"{V1}/research/ask",
            json={"question": question["question"], "as_of": question["as_of"]},
        )
        wall_ms = (time.perf_counter() - started) * 1000
        assert response.status_code == 201, (question["id"], response.text)
        body = response.json()
        stored = client.get(f"{V1}/research/runs/{body['run_id']}")
        assert stored.status_code == 200 and stored.json()["answer"] == body["answer"]
        assert body["answer"]["model"]["used"] is False  # model-free run
        retrieval_versions.add(body["answer"]["retrieval_version"])
        results.append(score(question, body, wall_ms, markers))

    summary = summarize(results)
    meta = {
        "Date (UTC)": datetime.now(UTC).date().isoformat(),
        "Mode": "model-free (no LLM configured; deterministic template/evidence/abstention)",
        "Questions file SHA-256": hashlib.sha256(QUESTIONS_FILE.read_bytes()).hexdigest()[:16],
        "Retrieval version": ", ".join(sorted(retrieval_versions)),
        "Database": "PostgreSQL 17 (testcontainers), Postgres full-text search baseline",
        "Commit": os.environ.get("GITHUB_SHA", "")[:12] or "local working tree",
    }
    known = load_known_failures()
    markdown = render_markdown(summary, results, meta, known)
    target = Path(os.environ.get("WI_EVAL_RESULTS") or tmp_path / "results.md")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(markdown, encoding="utf-8", newline="\n")

    # Hard gates: never allowed to fail, not even as a known failure.
    for gate in (
        "all citation IDs resolve",
        "no unsupported claims in critical tests",
        "no private leakage",
    ):
        assert summary.gates[gate], f"MVP gate failed: {gate}\n{markdown}"
    # Everything else is reported honestly and pinned: new failures are regressions, fixed
    # known failures must be removed from known_failures.json.
    failing = {r.id for r in results if r.failures}
    assert failing - set(known) == set(), f"new benchmark failures\n{markdown}"
    assert set(known) - failing == set(), "known failures now pass: update known_failures.json"
