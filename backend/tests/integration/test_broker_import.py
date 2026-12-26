"""IBKR import -> ledger, lots, snapshots and reconciliation (WI-15). SYNTHETIC data only.

Fixtures come from ``tests/support/ibkr_fixtures.py`` (invented account, symbols and amounts).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.db import transaction
from app.core.models import Workspace
from app.ingestion.examples import IBKR_FLEX
from app.ingestion.models import SourceEvent
from app.ingestion.profile_service import create_profile_version
from app.ingestion.profiles import IbkrFlexProfileConfig
from app.ledger.enums import AccountSubtype
from app.ledger.models import Account, BalanceSnapshot, JournalEntry, Posting
from app.market_data.models import FxRate, PriceKind
from app.portfolio.models import (
    BrokerEvent,
    CostLot,
    Instrument,
    InstrumentIdentifier,
    LotDisposal,
    PositionSnapshot,
)
from tests.support import ibkr_fixtures as fx
from tests.support.imports import api_client, drain, import_settings

pytestmark = pytest.mark.integration
V1 = "/api/v1"


@pytest.fixture(scope="module")
def blob_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("broker-blobs")


@pytest.fixture
def settings_db(postgres_url: str, blob_dir: Path) -> Settings:
    return import_settings(postgres_url, blob_dir)


@pytest.fixture
def api(settings_db: Settings, new_workspace: Workspace) -> Iterator[TestClient]:
    with api_client(settings_db, new_workspace.id) as client:
        yield client


@pytest.fixture
def ws(new_workspace: Workspace) -> uuid.UUID:
    return new_workspace.id


@pytest.fixture
def profile(session_factory: sessionmaker[Session], ws: uuid.UUID) -> uuid.UUID:
    with transaction(session_factory) as s:
        return create_profile_version(
            s, workspace_id=ws, name="Synthetic IBKR Flex", configuration=IBKR_FLEX
        ).id


def _upload(api: TestClient, data: bytes, profile: uuid.UUID) -> tuple[int, dict[str, Any]]:
    resp = api.post(
        f"{V1}/imports",
        files={"file": ("synthetic.xml", data, "application/xml")},
        data={"profile_id": str(profile)},
    )
    return resp.status_code, resp.json()


def _import(
    api: TestClient,
    factory: sessionmaker[Session],
    settings: Settings,
    data: bytes,
    profile: uuid.UUID,
) -> dict[str, Any]:
    code, body = _upload(api, data, profile)
    assert code == 201, body
    drain(factory, settings)
    got = api.get(f"{V1}/imports/{body['id']}")
    assert got.status_code == 200
    result: dict[str, Any] = got.json()
    return result


def _rows(api: TestClient, import_id: str) -> dict[int, dict[str, Any]]:
    resp = api.get(f"{V1}/imports/{import_id}/rows")
    assert resp.status_code == 200
    return {r["row_number"]: r for r in resp.json()["items"]}


def _approve(api: TestClient, batch: dict[str, Any], **body: Any) -> tuple[int, dict[str, Any]]:
    resp = api.post(
        f"{V1}/imports/{batch['id']}/approve", json={"revision": batch["revision"], **body}
    )
    return resp.status_code, resp.json()


def _account(s: Session, ws: uuid.UUID, subtype: AccountSubtype, currency: str | None) -> Account:
    stmt = select(Account).where(Account.workspace_id == ws, Account.subtype == subtype)
    if currency is not None:
        stmt = stmt.where(Account.currency == currency)
    return s.scalars(stmt).one()


def _balance(s: Session, ws: uuid.UUID, account_id: uuid.UUID) -> Decimal:
    total = s.scalar(
        select(func.coalesce(func.sum(Posting.signed_amount_native), 0)).where(
            Posting.workspace_id == ws, Posting.account_id == account_id
        )
    )
    return Decimal(total or 0)


def _items(batch: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    return [i for i in batch["reconciliation"]["items"] if i["kind"] == kind]


def _instrument(s: Session, conid: str) -> uuid.UUID:
    return s.scalars(
        select(InstrumentIdentifier.instrument_id).where(
            InstrumentIdentifier.namespace == "IBKR_CONID",
            InstrumentIdentifier.identifier == conid,
            InstrumentIdentifier.valid_to.is_(None),
        )
    ).one()


# --------------------------------------------------------------------------- golden scenario


def test_golden_scenario_posts_marks_unknown_basis_and_reconciles(
    api: TestClient,
    session_factory: sessionmaker[Session],
    settings_db: Settings,
    ws: uuid.UUID,
    profile: uuid.UUID,
) -> None:
    batch = _import(api, session_factory, settings_db, fx.golden(), profile)
    assert batch["status"] == "validated", batch
    assert batch["account_id"] is None
    assert batch["counters"]["rows"] == 6 and batch["counters"]["valid"] == 6

    code, approval = _approve(api, batch)
    assert code == 201, approval
    # contribution, fee, buy, dividend, partial sell posted; SYNC sell kept for review.
    assert approval["accepted"] == 5 and len(approval["entry_ids"]) == 5

    rows = _rows(api, batch["id"])
    by_ext = {r["external_id"]: r for r in rows.values()}
    assert by_ext["5100003"]["status"] == "needs_review"
    assert by_ext["5100003"]["review_reason"] == "unknown_basis"
    assert by_ext["5100003"]["entry_id"] is None
    assert by_ext["5100003"]["source_event_id"] is not None
    assert all(r["status"] == "posted" for ext, r in by_ext.items() if ext != "5100003")

    with transaction(session_factory) as s:
        cash = _account(s, ws, AccountSubtype.BROKER_CASH, "USD")
        security = _account(s, ws, AccountSubtype.BROKER_SECURITY, "USD")
        assert "SYNTH0001" not in cash.label and cash.institution_alias.startswith("ibkr-")
        fees = _account(s, ws, AccountSubtype.FEES, None)
        income = _account(s, ws, AccountSubtype.INVESTMENT_INCOME, None)
        realized = _account(s, ws, AccountSubtype.REALIZED_GAIN_LOSS, None)
        suspense = _account(s, ws, AccountSubtype.SUSPENSE, "USD")
        # Ledger cash: 5000 - 10 - (1002.5 + 1) + 4 + (440 - 1); the SYNC sale is not posted.
        assert _balance(s, ws, cash.id) == Decimal("4429.5")
        assert _balance(s, ws, suspense.id) == Decimal("-5000")  # contribution, once
        assert _balance(s, ws, fees.id) == Decimal("12")  # monthly fee + 2 commissions
        assert _balance(s, ws, income.id) == Decimal("-4")
        # Known basis: 4/10 of 1002.5 = 401 -> gain 39 (credit).
        assert _balance(s, ws, realized.id) == Decimal("-39")
        assert _balance(s, ws, security.id) == Decimal("601.5")
        syna, sync = _instrument(s, "900001"), _instrument(s, "900003")
        qty = s.scalar(
            select(func.sum(Posting.signed_quantity)).where(
                Posting.workspace_id == ws, Posting.instrument_id == syna
            )
        )
        assert qty == Decimal(6)
        types = sorted(s.scalars(select(JournalEntry.type).where(JournalEntry.workspace_id == ws)))
        assert types == ["fee", "income", "trade", "trade", "transfer"]

        lots = {
            lot.instrument_id: lot
            for lot in s.scalars(select(CostLot).where(CostLot.workspace_id == ws))
        }
        assert lots[syna].basis_quality == "known"
        assert lots[syna].cost_native == Decimal("1002.5")
        assert lots[syna].remaining_quantity == Decimal(6)
        assert lots[sync].basis_quality == "unknown" and lots[sync].cost_native is None
        assert lots[sync].remaining_quantity == 0 and lots[sync].acquired_date is None
        disposals = {
            d.lot_id: d
            for d in s.scalars(select(LotDisposal).where(LotDisposal.workspace_id == ws))
        }
        assert disposals[lots[syna].id].allocated_cost_native == Decimal("401")
        assert disposals[lots[syna].id].proceeds_native == Decimal("440")
        assert disposals[lots[syna].id].fee_native == Decimal("1")
        assert disposals[lots[sync].id].allocated_cost_native is None

        kinds = sorted(s.scalars(select(BrokerEvent.kind).where(BrokerEvent.workspace_id == ws)))
        assert kinds == ["buy", "deposit", "dividend", "fee", "sell", "sell"]
        snapshots = s.scalars(
            select(PositionSnapshot).where(PositionSnapshot.workspace_id == ws)
        ).all()
        assert {p.instrument_id: p.quantity for p in snapshots} == {syna: 6, sync: 2}
        closing = s.scalars(
            select(BalanceSnapshot).where(
                BalanceSnapshot.workspace_id == ws, BalanceSnapshot.kind == "closing"
            )
        ).one()
        assert closing.signed_amount_native == fx.GOLDEN_CLOSING_CASH

    batch = api.get(f"{V1}/imports/{batch['id']}").json()
    assert batch["counters"]["needs_review"] == 1
    positions = {i["instrument_id"]: i for i in _items(batch, "position")}
    assert positions[str(syna)]["status"] == "matched"
    assert positions[str(sync)]["status"] == "unverified"
    assert positions[str(sync)]["reasons"] == ["opening_position_unknown"]
    (cash_check,) = _items(batch, "cash")
    # The unposted unknown-basis sale is the whole, explicit difference.
    assert cash_check["status"] == "discrepancy"
    assert Decimal(cash_check["difference"]) == Decimal("59")
    assert Decimal(cash_check["pending"]) == Decimal("59")
    assert "events_pending_review" in cash_check["reasons"]
    assert batch["status"] == "discrepancy"
    assert batch["reconciliation"]["status"] == "discrepancy"


# --------------------------------------------------------------------------- success fixture


def test_success_report_reconciles_and_counts_each_movement_once(
    api: TestClient,
    session_factory: sessionmaker[Session],
    settings_db: Settings,
    ws: uuid.UUID,
    profile: uuid.UUID,
) -> None:
    batch = _import(api, session_factory, settings_db, fx.success(), profile)
    # The adapter ignores the ORDER/SUMMARY aggregates (not events), so nothing needs review.
    assert batch["status"] == "validated"
    code, approval = _approve(api, batch)
    assert code == 201, approval
    assert approval["accepted"] == 9  # 3 executions + 6 cash transactions (aggregates ignored)

    with transaction(session_factory) as s:
        cash = _account(s, ws, AccountSubtype.BROKER_CASH, "USD")
        assert _balance(s, ws, cash.id) == fx.CLOSING_CASH
        income = _account(s, ws, AccountSubtype.INVESTMENT_INCOME, None)
        assert _balance(s, ws, income.id) == Decimal("-4.00")  # dividend once
        taxes = _account(s, ws, AccountSubtype.TAXES, None)
        assert _balance(s, ws, taxes.id) == Decimal("0.60")
        interest = _account(s, ws, AccountSubtype.INTEREST, None)
        assert _balance(s, ws, interest.id) == Decimal("-1.23")
        lots = s.scalars(select(CostLot).where(CostLot.workspace_id == ws)).all()
        assert all(lot.basis_quality == "known" for lot in lots) and len(lots) == 2

    batch = api.get(f"{V1}/imports/{batch['id']}").json()
    statuses = {i["kind"] + ":" + i["status"] for i in batch["reconciliation"]["items"]}
    assert statuses == {"position:matched", "cash:matched"}
    assert len(_items(batch, "position")) == 2
    assert batch["status"] == "reconciled"
    assert batch["reconciliation"]["status"] == "reconciled"


def test_repeated_and_overlapping_reports_are_no_ops(
    api: TestClient,
    session_factory: sessionmaker[Session],
    settings_db: Settings,
    ws: uuid.UUID,
    profile: uuid.UUID,
) -> None:
    batch = _import(api, session_factory, settings_db, fx.success(), profile)
    code, approval = _approve(api, batch)
    assert code == 201
    # Same approval again: idempotent replay.
    code, replay = _approve(api, batch)
    assert code == 200 and replay["replayed"] is True

    # Same bytes again: the existing batch.
    code, again = _upload(api, fx.success(), profile)
    assert code == 200 and again["reimport"] is True and again["id"] == batch["id"]

    with transaction(session_factory) as s:
        entries_before = s.scalar(
            select(func.count()).select_from(JournalEntry).where(JournalEntry.workspace_id == ws)
        )
        lots_before = s.scalar(
            select(func.count()).select_from(CostLot).where(CostLot.workspace_id == ws)
        )

    # A different file with the same (plus repeated) executions: every stable ID is known.
    overlap = _import(api, session_factory, settings_db, fx.duplicated_executions(), profile)
    rows = _rows(api, overlap["id"]).values()
    assert {r["status"] for r in rows} == {"duplicate"}
    code, approval = _approve(api, overlap)
    assert code == 201 and approval["accepted"] == 0 and approval["skipped"] == len(rows)

    with transaction(session_factory) as s:
        assert entries_before == s.scalar(
            select(func.count()).select_from(JournalEntry).where(JournalEntry.workspace_id == ws)
        )
        assert lots_before == s.scalar(
            select(func.count()).select_from(CostLot).where(CostLot.workspace_id == ws)
        )
        cash = _account(s, ws, AccountSubtype.BROKER_CASH, "USD")
        assert _balance(s, ws, cash.id) == fx.CLOSING_CASH
        # Instruments are shared reference data: one row per conid.
        assert (
            s.scalar(
                select(func.count())
                .select_from(InstrumentIdentifier)
                .where(
                    InstrumentIdentifier.namespace == "IBKR_CONID",
                    InstrumentIdentifier.identifier == "900001",
                )
            )
            == 1
        )
        assert s.scalar(select(func.count()).select_from(Instrument)) >= 2
    overlap = api.get(f"{V1}/imports/{overlap['id']}").json()
    assert {i["status"] for i in overlap["reconciliation"]["items"]} == {"matched"}


# --------------------------------------------------------------------------- deposit overlap


def test_deposit_reported_twice_needs_a_decision_and_is_not_double_counted(
    api: TestClient,
    session_factory: sessionmaker[Session],
    settings_db: Settings,
    ws: uuid.UUID,
    profile: uuid.UUID,
) -> None:
    batch = _import(api, session_factory, settings_db, fx.deposit_dividend_overlap(), profile)
    assert batch["status"] == "review_required"
    rows = _rows(api, batch["id"])
    candidate = next(r for r in rows.values() if r["external_id"] == "7000099")
    assert candidate["status"] == "duplicate_candidate"
    assert candidate["duplicate"]["reason"] == "cross_section_overlap"
    assert [d["row_number"] for d in batch["duplicate_candidates"]] == [candidate["row_number"]]

    code, err = _approve(api, batch)
    assert code == 422 and err["code"] == "decision_required"

    code, approval = _approve(
        api, batch, decisions=[{"row_number": candidate["row_number"], "action": "skip"}]
    )
    assert code == 201, approval
    with transaction(session_factory) as s:
        suspense = _account(s, ws, AccountSubtype.SUSPENSE, "USD")
        assert _balance(s, ws, suspense.id) == Decimal("-4800")  # 5000 in, 200 out: once
        income = _account(s, ws, AccountSubtype.INVESTMENT_INCOME, None)
        assert _balance(s, ws, income.id) == Decimal("-4.00")
        assert (
            s.scalar(
                select(func.count())
                .select_from(SourceEvent)
                .where(SourceEvent.workspace_id == ws, SourceEvent.external_id == "7000099")
            )
            == 0
        )
    batch = api.get(f"{V1}/imports/{batch['id']}").json()
    assert batch["status"] == "reconciled"


def test_accepting_the_overlapping_deposit_shows_a_cash_discrepancy(
    api: TestClient,
    session_factory: sessionmaker[Session],
    settings_db: Settings,
    ws: uuid.UUID,
    profile: uuid.UUID,
) -> None:
    batch = _import(api, session_factory, settings_db, fx.deposit_dividend_overlap(), profile)
    candidate = next(r for r in _rows(api, batch["id"]).values() if r["external_id"] == "7000099")
    code, _ = _approve(
        api, batch, decisions=[{"row_number": candidate["row_number"], "action": "accept"}]
    )
    assert code == 201
    batch = api.get(f"{V1}/imports/{batch['id']}").json()
    (cash_check,) = _items(batch, "cash")
    assert cash_check["status"] == "discrepancy"
    assert Decimal(cash_check["difference"]) == Decimal("-5000")
    assert batch["status"] == "discrepancy"


# --------------------------------------------------------------------------- corporate actions


def test_commission_in_another_currency_uses_its_own_fx_rate(
    api: TestClient,
    session_factory: sessionmaker[Session],
    settings_db: Settings,
    ws: uuid.UUID,
    profile: uuid.UUID,
) -> None:
    with transaction(session_factory) as s:
        rate = FxRate(
            base_currency="USD",
            quote_currency="CRC",
            rate_date=date(2026, 4, 1),
            price_kind=PriceKind.REFERENCE,
            rate=Decimal("500"),
            source=f"synthetic-{uuid.uuid4()}",
        )
        s.add(rate)
        s.flush()
        rate_id = rate.id
    batch = _import(api, session_factory, settings_db, fx.cross_currency_commissions(), profile)
    code, approval = _approve(api, batch, fx_rate_id=str(rate_id))
    assert code == 201, approval
    assert approval["accepted"] == 3

    with transaction(session_factory) as s:
        usd_cash = _account(s, ws, AccountSubtype.BROKER_CASH, "USD")
        crc_cash = _account(s, ws, AccountSubtype.BROKER_CASH, "CRC")
        # USD: deposit - USD trade - USD commission of the CRC trade.
        assert _balance(s, ws, usd_cash.id) == Decimal("5000") - 200 - 2
        # CRC: CRC trade - CRC commission of the USD trade.
        assert _balance(s, ws, crc_cash.id) == Decimal("-75000") - 750
        fees = _account(s, ws, AccountSubtype.FEES, None)
        fee_rates = {
            (p.currency, p.fx_rate_id)
            for p in s.scalars(
                select(Posting).where(Posting.workspace_id == ws, Posting.account_id == fees.id)
            )
        }
        assert fee_rates == {("USD", None), ("CRC", rate_id)}


def test_unsupported_corporate_action_blocks_the_instrument(
    api: TestClient,
    session_factory: sessionmaker[Session],
    settings_db: Settings,
    ws: uuid.UUID,
    profile: uuid.UUID,
) -> None:
    batch = _import(api, session_factory, settings_db, fx.corporate_action(), profile)
    assert batch["status"] == "review_required"
    code, approval = _approve(api, batch)
    assert code == 201, approval
    rows = _rows(api, batch["id"])
    action = next(r for r in rows.values() if r["event_type"] == "corporate_action")
    assert action["status"] == "needs_review"
    assert action["review_reason"] == "unsupported_corporate_action"
    # Trades dated before the action are still posted.
    assert approval["accepted"] == 9

    with transaction(session_factory) as s:
        syna = _instrument(s, "900001")
        assert (
            s.scalar(
                select(func.count())
                .select_from(BrokerEvent)
                .where(BrokerEvent.workspace_id == ws, BrokerEvent.kind == "corporate_action")
            )
            == 1
        )
    batch = api.get(f"{V1}/imports/{batch['id']}").json()
    positions = {i["instrument_id"]: i for i in _items(batch, "position")}
    assert positions[str(syna)]["status"] == "blocked"
    assert positions[str(syna)]["reasons"] == ["unsupported_corporate_action"]
    assert batch["reconciliation"]["status"] == "unverified"
    assert batch["status"] == "posted"


def test_missing_sections_leave_checks_unverified(
    api: TestClient,
    session_factory: sessionmaker[Session],
    settings_db: Settings,
    ws: uuid.UUID,
    profile: uuid.UUID,
) -> None:
    # The default profile rejects the file (WI-13); a profile that only requires the event
    # sections accepts it, and the snapshot checks cannot be verified.
    code, body = _upload(api, fx.missing_sections(), profile)
    assert code == 201
    drain(session_factory, settings_db)
    assert api.get(f"{V1}/imports/{body['id']}").json()["status"] == "failed"
    with transaction(session_factory) as s:
        relaxed = create_profile_version(
            s,
            workspace_id=ws,
            name="Synthetic IBKR Flex (events only)",
            configuration=IbkrFlexProfileConfig(
                required_sections=("AccountInformation", "Trades", "CashTransactions")
            ),
        ).id
    batch = _import(api, session_factory, settings_db, fx.missing_sections(), relaxed)
    code, _ = _approve(api, batch)
    assert code == 201
    batch = api.get(f"{V1}/imports/{batch['id']}").json()
    statuses = {i["status"] for i in batch["reconciliation"]["items"]}
    assert statuses == {"unverified"}
    assert batch["reconciliation"]["status"] == "unverified"
    assert batch["status"] == "posted"


def test_account_id_is_rejected_for_broker_reports(
    api: TestClient, profile: uuid.UUID, session_factory: sessionmaker[Session], ws: uuid.UUID
) -> None:
    resp = api.post(
        f"{V1}/imports",
        files={"file": ("synthetic.xml", fx.success(), "application/xml")},
        data={"profile_id": str(profile), "account_id": str(uuid.uuid4())},
    )
    assert resp.status_code == 422
    assert resp.json()["code"] == "account_not_applicable"
