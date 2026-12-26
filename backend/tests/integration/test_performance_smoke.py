"""Smoke run of the performance harness (small sample; generous ceilings, not the goals).

The real measurements are produced by ``scripts/perf_benchmark.py`` into
``docs/evaluation/performance.md``; this only proves the harness works end to end on CI and
catches order-of-magnitude regressions.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.demo.ingest import ensure_session, ingest_demo
from tests.eval.performance import (
    COMMON_QUERIES,
    measure_queries,
    measure_staging,
    render_markdown,
    synthetic_card_csv,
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


@pytest.fixture
def loaded(
    demo_postgres_url: str, tmp_path: Path, demo_session_factory: sessionmaker[Session]
) -> Iterator[tuple[TestClient, Settings]]:
    settings = demo_settings(demo_postgres_url, tmp_path)
    wipe_owner(demo_session_factory)
    wipe_research(demo_session_factory)
    with demo_client(settings) as client:
        ensure_session(client, username="demo", password=PASSWORD, workspace_name="Perf smoke")
        ingest_demo(
            client,
            DEMO_DATA,
            run_jobs=lambda: drain(demo_session_factory, settings),
            research=False,
        )
        yield client, settings
    wipe_owner(demo_session_factory)
    wipe_research(demo_session_factory)


def test_synthetic_csv_is_deterministic() -> None:
    data = synthetic_card_csv(1000, seed=7)
    assert data == synthetic_card_csv(1000, seed=7)
    assert data.count(b"\n") == 1001 and b"TXN-PERF-7-00999" in data


def test_performance_harness_smoke(
    loaded: tuple[TestClient, Settings], demo_session_factory: sessionmaker[Session]
) -> None:
    client, settings = loaded
    workspace = client.get("/api/v1/workspace").json()["id"]
    profiles = client.get("/api/v1/import-profiles", headers={"X-Workspace-ID": workspace}).json()
    profile = next(p["id"] for p in profiles if p["name"] == "Demo USD credit card (CSV)")
    account = client.post(
        "/api/v1/accounts",
        json={
            "label": "Perf smoke card",
            "type": "liability",
            "subtype": "credit_card",
            "currency": "USD",
        },
    ).json()["id"]
    staging = measure_staging(
        client,
        account_id=account,
        profile_id=profile,
        run_jobs=lambda: drain(demo_session_factory, settings),
    )
    assert staging.status == "validated" and staging.rows == 1000
    assert staging.total_s < 60  # ceiling for slow CI runners; the goal (< 5 s) is reported
    queries = measure_queries(client, repeats=3, warmup=1)
    assert [q.status for q in queries] == [200] * len(COMMON_QUERIES)
    report = render_markdown([staging], queries, {"Run": "smoke"})
    assert "1k-row CSV staging" in report and "holdings" in report
