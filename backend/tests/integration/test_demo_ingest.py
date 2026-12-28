"""The SYNTHETIC demo dataset loads through the real API and pipeline, idempotently (WI-23).

First-run setup + CSRF, profile/account creation, uploads, worker parsing (drained in-process),
approval, IBKR Flex, FX/price CSV and offline SEC/FRED replay - then the read side (holdings,
reconciliation, transfers, research) shows the expected synthetic totals and data-quality
flags. A second run changes nothing.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.demo.ingest import ensure_session, ingest_demo
from tests.support.demo import (
    DEMO_DATA,
    PASSWORD,
    demo_client,
    demo_settings,
    wipe_owner,
    wipe_research,
)
from tests.support.golden import assert_body
from tests.support.imports import drain

pytestmark = pytest.mark.integration

V1 = "/api/v1"
MANIFEST: dict[str, Any] = json.loads((DEMO_DATA / "manifest.json").read_text(encoding="utf-8"))


@pytest.fixture
def settings_db(demo_postgres_url: str, tmp_path: Path) -> Settings:
    return demo_settings(demo_postgres_url, tmp_path)


@pytest.fixture
def api(settings_db: Settings, demo_session_factory: sessionmaker[Session]) -> Iterator[TestClient]:
    wipe_owner(demo_session_factory)
    wipe_research(demo_session_factory)
    with demo_client(settings_db) as client:
        ensure_session(client, username="demo", password=PASSWORD, workspace_name="Synthetic demo")
        yield client
    wipe_owner(demo_session_factory)
    wipe_research(demo_session_factory)


def _ingest(api: TestClient, factory: sessionmaker[Session], settings: Settings) -> Any:
    return ingest_demo(api, DEMO_DATA, run_jobs=lambda: drain(factory, settings))


def test_demo_ingest_is_complete_and_idempotent(
    api: TestClient, demo_session_factory: sessionmaker[Session], settings_db: Settings
) -> None:
    first = _ingest(api, demo_session_factory, settings_db)
    outcomes = first.outcomes()
    for item in MANIFEST["load_order"]:
        if item["kind"] in ("statement", "ibkr"):
            assert outcomes[f"import:{item['file']}"] == "approved", item
    research = {k: v for k, v in outcomes.items() if k.startswith("research:")}
    assert research and set(research.values()) <= {"synced", "indexed"}, research
    by_step = {s["step"]: s for s in first.steps}
    overlap = next(i for i in MANIFEST["load_order"] if i.get("overlapping_ids"))
    assert by_step[f"import:{overlap['file']}"]["skipped"] == overlap["overlapping_ids"]

    expected = MANIFEST["expected"]
    accounts = {a["label"]: a for a in api.get(f"{V1}/accounts").json()}
    for label, key in (
        ("Demo colon checking", "crc_checking_closing"),
        ("Demo dollar checking", "usd_checking_closing"),
    ):
        rec = api.get(f"{V1}/accounts/{accounts[label]['id']}/reconciliation").json()
        assert rec["status"] == "reconciled", (label, rec)
        assert Decimal(rec["ledger_balance"]) == Decimal(expected[key])
        assert_body(f"reconciliation_{key}", rec)

    transfers = api.get(f"{V1}/transfers").json()
    items = transfers["items"] if isinstance(transfers, dict) else transfers
    broker = [t for t in items if t["inflow"]["account_subtype"] == "broker_cash"]
    assert len(broker) == 1  # the contribution, proposed as the README walkthrough says
    assert len(items) >= expected["card_payment_transfers"] + len(broker)

    holdings = api.get(
        f"{V1}/portfolio/holdings", params={"as_of": MANIFEST["period"]["end"], "currency": "USD"}
    ).json()
    flags = {h["symbol"]: h for h in holdings["items"] if h["kind"] == "security"}
    assert set(flags) == set(expected["broker_positions"])
    assert holdings["known_cash"] is not None
    assert Decimal(holdings["known_cash"]) == Decimal(expected["broker_closing_cash"])
    for symbol in expected["price_fresh"]:
        assert flags[symbol]["status"] == "valued" or not flags[symbol]["quality"], flags[symbol]
    for symbol in expected["price_stale"]:
        assert "price_stale" in flags[symbol]["quality"], flags[symbol]

    early = api.get(
        f"{V1}/portfolio/holdings",
        params={"as_of": expected["missing_price_as_of"], "currency": "USD"},
    ).json()
    early_flags = {h["symbol"]: h for h in early["items"] if h["kind"] == "security"}
    for symbol in expected["price_missing"]:
        assert early_flags[symbol]["market_value"] is None  # unknown, never zero
    assert early["total"] is None and early["status"] != "complete"
    assert early["missing_inputs"]

    # Second run: nothing new anywhere.
    second = _ingest(api, demo_session_factory, settings_db)
    again = second.outcomes()
    for item in MANIFEST["load_order"]:
        if item["kind"] in ("statement", "ibkr"):
            assert again[f"import:{item['file']}"] == "already_approved"
        if item["kind"] in ("fx", "prices"):
            step = next(s for s in second.steps if s["step"] == f"{item['kind']}:{item['file']}")
            assert step["inserted"] == 0
    created = [k for k, v in again.items() if v == "created"]
    assert not created, created
    assert len(api.get(f"{V1}/accounts").json()) == len(accounts)
    assert len(api.get(f"{V1}/imports").json()) == sum(
        1 for i in MANIFEST["load_order"] if i["kind"] in ("statement", "ibkr")
    )
