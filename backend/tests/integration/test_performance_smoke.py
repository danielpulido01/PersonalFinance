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
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.db import make_session_factory, transaction
from app.core.models import Workspace
from app.demo.ingest import ensure_session, ingest_demo
from tests.eval.performance import (
    COMMON_QUERIES,
    DEPOSIT_DATES,
    DEPOSIT_QUERIES,
    V1,
    add_deposit_year,
    measure_queries,
    measure_staging,
    render_markdown,
    synthetic_card_csv,
)
from tests.support.db import create_database, upgrade_head
from tests.support.demo import (
    DEMO_DATA,
    PASSWORD,
    demo_client,
    demo_settings,
)
from tests.support.imports import drain

pytestmark = pytest.mark.integration

Factory = sessionmaker[Session]


@pytest.fixture
def loaded(postgres_url: str, tmp_path: Path) -> Iterator[tuple[TestClient, Settings, Factory]]:
    """The demo in a database of its own: the deposit year adds global prices and rates."""
    url = create_database(postgres_url, "wi_perf_smoke")
    upgrade_head(url)
    engine = create_engine(url, hide_parameters=True)
    factory = make_session_factory(engine)
    settings = demo_settings(url, tmp_path)
    try:
        with demo_client(settings) as client:
            ensure_session(client, username="demo", password=PASSWORD, workspace_name="Perf smoke")
            ingest_demo(
                client, DEMO_DATA, run_jobs=lambda: drain(factory, settings), research=False
            )
            yield client, settings, factory
    finally:
        engine.dispose()


def test_synthetic_csv_is_deterministic() -> None:
    data = synthetic_card_csv(1000, seed=7)
    assert data == synthetic_card_csv(1000, seed=7)
    assert data.count(b"\n") == 1001 and b"TXN-PERF-7-00999" in data


def test_performance_harness_smoke(loaded: tuple[TestClient, Settings, Factory]) -> None:
    client, settings, factory = loaded
    profiles = client.get("/api/v1/import-profiles").json()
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
        run_jobs=lambda: drain(factory, settings),
    )
    assert staging.status == "validated" and staging.rows == 1000
    assert staging.total_s < 60  # ceiling for slow CI runners; the goal (< 5 s) is reported
    queries = measure_queries(client, repeats=3, warmup=1)
    assert [q.status for q in queries] == [200] * len(COMMON_QUERIES)
    with transaction(factory) as session:
        add_deposit_year(session, session.scalars(select(Workspace.id)).one())
    deposits = measure_queries(client, DEPOSIT_QUERIES, repeats=1, warmup=0)
    for _, path in DEPOSIT_QUERIES:  # every deposit date is valued, with fresh prices and rates
        body = client.get(V1 + path).json()
        assert body["data_coverage"]["flow_dates"] == DEPOSIT_DATES + 1  # and one of the demo
        assert body["twr"]["status"] == "available"
    queries += deposits
    report = render_markdown([staging], queries, {"Run": "smoke"})
    assert "1k-row CSV staging" in report and "holdings" in report
