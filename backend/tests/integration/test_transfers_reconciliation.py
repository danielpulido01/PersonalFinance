"""WI-08 golden scenarios: transfers and statement reconciliation (SYNTHETIC data only).

* bank + card statements reconcile, the card repayment becomes an internal transfer after the
  owner confirms it, and nothing is counted twice;
* a later statement is checked against the ledger without re-booking its opening balance;
* a cross-currency (CRC -> USD) transfer is booked at the executed rate of both amounts;
* a wrong closing balance and a rejected row are discrepancies with amounts and rows;
* a statement without balances is unverified;
* ambiguous candidates need the owner to pick one.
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
from app.ingestion.examples import CRC_CHECKING, USD_CARD
from app.ingestion.models import ImportBatch
from app.ledger.enums import AccountSubtype, AccountType, EntryStatus, EntryType
from app.ledger.models import Account, BalanceSnapshot, JournalEntry, Posting, TransferMatch
from app.ledger.service import create_account
from app.market_data.models import FxRate, PriceKind
from tests.support import reconciliation_fixtures as fx
from tests.support.imports import (
    api_client,
    card_csv,
    card_rows,
    drain,
    import_settings,
    make_profile,
    upload,
)
from tests.support.ingestion_fixtures import crc_checking_csv, crc_closing

pytestmark = pytest.mark.integration
V1 = "/api/v1"


@pytest.fixture(scope="module")
def blob_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("blobs-wi08")


@pytest.fixture
def settings_db(postgres_url: str, blob_dir: Path) -> Settings:
    return import_settings(postgres_url, blob_dir)


@pytest.fixture
def ws(new_workspace: Workspace) -> uuid.UUID:
    return new_workspace.id


@pytest.fixture
def api(settings_db: Settings, ws: uuid.UUID) -> Iterator[TestClient]:
    with api_client(settings_db, ws) as client:
        yield client


def _tag() -> str:
    """Random letters-only suffix (digit runs would look like an account number)."""
    return uuid.uuid4().hex[:8].translate(str.maketrans("0123456789", "ghijklmnop"))


class Harness:
    def __init__(
        self,
        api: TestClient,
        factory: sessionmaker[Session],
        settings: Settings,
        ws: uuid.UUID,
    ) -> None:
        self.api, self.factory, self.settings, self.ws = api, factory, settings, ws

    def account(self, kind: str, currency: str = "USD") -> uuid.UUID:
        spec = {
            "checking": (AccountType.ASSET, AccountSubtype.CHECKING),
            "savings": (AccountType.ASSET, AccountSubtype.SAVINGS),
            "card": (AccountType.LIABILITY, AccountSubtype.CREDIT_CARD),
        }[kind]
        with transaction(self.factory) as s:
            return create_account(
                s,
                self.ws,
                label=f"Synthetic {kind} {currency} {_tag()}",
                type=spec[0],
                subtype=spec[1],
                currency=currency,
                actor="test",
            ).id

    def imported(self, data: bytes, account: uuid.UUID, profile: uuid.UUID) -> dict[str, Any]:
        code, body = upload(self.api, data, account_id=account, profile_id=profile)
        assert code == 201, body
        drain(self.factory, self.settings)
        return self.get_import(body["id"])

    def get_import(self, import_id: str) -> dict[str, Any]:
        resp = self.api.get(f"{V1}/imports/{import_id}")
        assert resp.status_code == 200, resp.json()
        out: dict[str, Any] = resp.json()
        return out

    def approve(self, batch: dict[str, Any], **body: Any) -> dict[str, Any]:
        resp = self.api.post(
            f"{V1}/imports/{batch['id']}/approve", json={"revision": batch["revision"], **body}
        )
        assert resp.status_code == 201, resp.json()
        return self.get_import(batch["id"])

    def load(
        self, data: bytes, account: uuid.UUID, profile: uuid.UUID, **body: Any
    ) -> dict[str, Any]:
        return self.approve(self.imported(data, account, profile), **body)

    def transfers(self, **params: str) -> list[dict[str, Any]]:
        resp = self.api.get(f"{V1}/transfers", params=params)
        assert resp.status_code == 200, resp.json()
        out: list[dict[str, Any]] = resp.json()
        return out

    def account_reconciliation(self, account: uuid.UUID) -> dict[str, Any]:
        resp = self.api.get(f"{V1}/accounts/{account}/reconciliation")
        assert resp.status_code == 200, resp.json()
        out: dict[str, Any] = resp.json()
        return out

    def balance(self, account: uuid.UUID) -> tuple[Decimal, Decimal]:
        """(native, book) sum of every posting on the account (corrections net out)."""
        with transaction(self.factory) as s:
            native, book = s.execute(
                select(
                    func.coalesce(func.sum(Posting.signed_amount_native), 0),
                    func.coalesce(func.sum(Posting.signed_amount_book), 0),
                ).where(Posting.workspace_id == self.ws, Posting.account_id == account)
            ).one()
            return Decimal(native), Decimal(book)

    def system_account(self, subtype: AccountSubtype, currency: str) -> uuid.UUID:
        with transaction(self.factory) as s:
            return s.scalars(
                select(Account.id).where(
                    Account.workspace_id == self.ws,
                    Account.subtype == subtype,
                    Account.currency == currency,
                )
            ).one()

    def open_suspense_debits(self, currency: str = "USD") -> Decimal:
        """Outflows still parked in review suspense by live (not reversed) entries.

        These are the rows that will become consumption/fees once categorized (WI-09).
        """
        suspense = self.system_account(AccountSubtype.SUSPENSE, currency)
        with transaction(self.factory) as s:
            total = s.scalar(
                select(func.coalesce(func.sum(Posting.signed_amount_native), 0))
                .join(JournalEntry, JournalEntry.id == Posting.entry_id)
                .where(
                    Posting.workspace_id == self.ws,
                    Posting.account_id == suspense,
                    Posting.signed_amount_native > 0,
                    JournalEntry.status == EntryStatus.POSTED,
                    JournalEntry.reversal_of.is_(None),
                )
            )
            return Decimal(total or 0)

    def opening_entries(self, account: uuid.UUID) -> int:
        with transaction(self.factory) as s:
            return int(
                s.scalar(
                    select(func.count(func.distinct(JournalEntry.id)))
                    .join(Posting, Posting.entry_id == JournalEntry.id)
                    .where(
                        JournalEntry.workspace_id == self.ws,
                        JournalEntry.type == EntryType.OPENING_BALANCE,
                        Posting.account_id == account,
                    )
                )
                or 0
            )


@pytest.fixture
def h(
    api: TestClient, session_factory: sessionmaker[Session], settings_db: Settings, ws: uuid.UUID
) -> Harness:
    return Harness(api, session_factory, settings_db, ws)


def _zero(value: str | None) -> bool:
    return value is not None and Decimal(value) == 0


# --------------------------------------------------------------------------- golden: bank + card


def test_bank_and_card_reconcile_and_repayment_is_not_double_counted(h: Harness) -> None:
    bank, card = h.account("checking"), h.account("card")
    bank_profile = make_profile(h.factory, h.ws, fx.USD_BANK)
    card_profile = make_profile(h.factory, h.ws, fx.USD_CARD_STATEMENT)

    parsed = h.imported(fx.bank_csv(fx.BANK_MARCH), bank, bank_profile)
    assert parsed["reconciliation"]["status"] == "pending"  # balances found, not approved yet
    assert parsed["reconciliation"]["basis"] == "statement_preview"
    assert _zero(parsed["reconciliation"]["difference"])

    bank_batch = h.approve(parsed)
    card_batch = h.load(fx.card_csv(fx.CARD_MARCH), card, card_profile)

    for batch, closing in ((bank_batch, "4374.92"), (card_batch, "-203.26")):
        rec = batch["reconciliation"]
        assert batch["status"] == "reconciled", rec
        assert rec["status"] == "reconciled" and rec["basis"] == "booked"
        assert Decimal(rec["closing_balance"]) == Decimal(closing)  # card: owed = negative
        assert _zero(rec["difference"]) and _zero(rec["ledger_difference"])
        assert rec["unmatched_rows"] == [] and rec["missing_inputs"] == []

    # Opening balances were anchored once each against opening equity (not income).
    assert h.opening_entries(bank) == 1 and h.opening_entries(card) == 1
    with transaction(h.factory) as s:
        snaps = s.scalars(select(BalanceSnapshot).where(BalanceSnapshot.account_id == card)).all()
        assert {(x.kind, x.signed_amount_native) for x in snaps} == {
            ("opening", Decimal("-600.00")),
            ("closing", Decimal("-203.26")),
        }

    # Only the repayment is a candidate; card purchases are consumption, never transfers.
    proposals = h.transfers()
    assert len(proposals) == 1
    t = proposals[0]
    assert t["kind"] == "card_repayment" and t["status"] == "proposed"
    assert t["requires_confirmation"] is True and t["ambiguous"] is False
    assert t["reference_match"] is True and t["business_days_apart"] == 2
    assert t["outflow"]["account_id"] == str(bank) and t["inflow"]["account_id"] == str(card)
    assert Decimal(t["outflow"]["amount"]) == Decimal("-500.00")

    # Before confirmation the repayment sits in suspense on both sides (would double count).
    before = h.open_suspense_debits()
    assert before == fx.CARD_MARCH_CONSUMPTION + fx.BANK_MARCH_OUTFLOWS_NOT_TRANSFER + Decimal(
        "500.00"
    )

    resp = h.api.post(f"{V1}/transfers/{t['id']}/confirm")
    assert resp.status_code == 200, resp.json()
    confirmed = resp.json()
    assert confirmed["status"] == "confirmed" and confirmed["requires_confirmation"] is False
    assert len(confirmed["entry_ids"]) == 2

    # After: the repayment is an internal transfer; only purchases/fees stay to be categorized.
    after = h.open_suspense_debits()
    assert after == fx.CARD_MARCH_CONSUMPTION + fx.BANK_MARCH_OUTFLOWS_NOT_TRANSFER
    clearing = h.system_account(AccountSubtype.TRANSFER_CLEARING, "USD")
    assert h.balance(clearing) == (0, 0)
    with transaction(h.factory) as s:
        entries = s.scalars(
            select(JournalEntry).where(
                JournalEntry.id.in_([uuid.UUID(e) for e in confirmed["entry_ids"]])
            )
        ).all()
        assert {e.type for e in entries} == {EntryType.TRANSFER}
        assert sorted(e.effective_date for e in entries) == [date(2026, 3, 10), date(2026, 3, 12)]
        accounts = {p.account_id for e in entries for p in e.postings}
        assert accounts == {bank, card, clearing}  # no expense, income or suspense leg
        # The imported suspense entries were reversed, not deleted.
        reversed_count = s.scalar(
            select(func.count())
            .select_from(JournalEntry)
            .where(JournalEntry.workspace_id == h.ws, JournalEntry.status == EntryStatus.REVERSED)
        )
        assert reversed_count == 2

    # Balances and reconciliation are unchanged by the re-pointing.
    assert h.balance(bank)[0] == Decimal("4374.92")
    assert h.balance(card)[0] == Decimal("-203.26")
    for account in (bank, card):
        view = h.account_reconciliation(account)
        assert view["status"] == "reconciled", view
        assert len(view["checkpoints"]) == 2
        assert all(_zero(c["difference"]) for c in view["checkpoints"])
        assert view["last_reconciled_date"] == "2026-03-31"
        assert [s["status"] for s in view["statements"]] == ["reconciled"]

    # Confirming again is an idempotent replay; the match no longer shows as open.
    again = h.api.post(f"{V1}/transfers/{t['id']}/confirm")
    assert again.status_code == 200 and again.json()["entry_ids"] == confirmed["entry_ids"]
    assert h.transfers() == []
    assert [x["id"] for x in h.transfers(status="confirmed")] == [t["id"]]
    rejected = h.api.post(f"{V1}/transfers/{t['id']}/reject")
    assert rejected.status_code == 409
    assert rejected.json()["code"] == "transfer_already_confirmed"

    # April: the opening balance is verified against the ledger, not booked a second time.
    april = h.load(fx.bank_csv(fx.BANK_APRIL), bank, bank_profile)
    assert april["reconciliation"]["status"] == "reconciled", april["reconciliation"]
    assert h.opening_entries(bank) == 1
    view = h.account_reconciliation(bank)
    assert view["status"] == "reconciled" and len(view["checkpoints"]) == 4
    assert view["last_reconciled_date"] == "2026-04-30"
    assert Decimal(view["ledger_balance"]) == Decimal("4274.92")


# --------------------------------------------------------------------------- cross-currency


def _rate(factory: sessionmaker[Session], day: date, rate: str) -> uuid.UUID:
    with transaction(factory) as s:
        row = FxRate(
            base_currency="USD",
            quote_currency="CRC",
            rate_date=day,
            price_kind=PriceKind.REFERENCE,
            rate=Decimal(rate),
            source=f"synthetic-{uuid.uuid4().hex[:10]}",
        )
        s.add(row)
        s.flush()
        return row.id


def test_cross_currency_transfer_uses_executed_amounts(h: Harness) -> None:
    crc = h.account("checking", "CRC")
    usd = h.account("savings", "USD")
    approval_rate = _rate(h.factory, date(2026, 2, 27), "510.25")
    _rate(h.factory, date(2026, 3, 10), "511.00")  # reference for the plausibility check only

    crc_batch = h.load(
        crc_checking_csv(),
        crc,
        make_profile(h.factory, h.ws, CRC_CHECKING),
        fx_rate_id=str(approval_rate),
    )
    assert crc_batch["reconciliation"]["status"] == "reconciled", crc_batch["reconciliation"]
    assert Decimal(crc_batch["reconciliation"]["closing_balance"]) == crc_closing()

    usd_statement = fx.statement(
        fx.MARCH, "1000.00", [(date(2026, 3, 13), "SYNTHETIC FX DEPOSIT", "580.00", "")]
    )
    usd_batch = h.load(fx.bank_csv(usd_statement), usd, make_profile(h.factory, h.ws, fx.USD_BANK))
    assert usd_batch["reconciliation"]["status"] == "reconciled"

    proposals = h.transfers()
    assert len(proposals) == 1
    t = proposals[0]
    assert t["cross_currency"] is True and t["kind"] == "internal_transfer"
    assert t["confidence"] != "high" and t["requires_confirmation"] is True
    assert Decimal(t["implied_rate"]) == Decimal("517.241379310345")
    assert t["outflow"]["currency"] == "CRC" and t["inflow"]["currency"] == "USD"

    resp = h.api.post(f"{V1}/transfers/{t['id']}/confirm")
    assert resp.status_code == 200, resp.json()

    with transaction(h.factory) as s:
        executed = s.scalars(select(FxRate).where(FxRate.source == f"transfer:{t['id']}")).one()
        assert executed.price_kind == PriceKind.ACTUAL
        assert executed.rate == Decimal("517.241379310345")  # 300000 CRC / 580 USD, no fee
        assert executed.rate_date == date(2026, 3, 12)
        match = s.get(TransferMatch, uuid.UUID(t["id"]))
        assert match is not None and match.entry_id is not None
    clearing = h.system_account(AccountSubtype.TRANSFER_CLEARING, "CRC")  # first leg's currency
    assert h.balance(clearing) == (0, 0)
    # Native balances are untouched; the CRC leg is now booked at the executed rate (=580 USD).
    assert h.balance(usd)[0] == Decimal("1580.00")
    assert h.balance(crc)[0] == crc_closing()
    for account in (crc, usd):
        assert h.account_reconciliation(account)["status"] == "reconciled"


def test_cross_currency_without_evidence_is_not_proposed(h: Harness) -> None:
    """Two executed amounts alone are not evidence: no reference and an implausible rate."""
    crc = h.account("checking", "CRC")
    usd = h.account("savings", "USD")
    approval_rate = _rate(h.factory, date(2026, 2, 27), "510.25")
    h.load(
        crc_checking_csv(),
        crc,
        make_profile(h.factory, h.ws, CRC_CHECKING),
        fx_rate_id=str(approval_rate),
    )
    usd_statement = fx.statement(
        fx.MARCH,
        "0.00",
        [(date(2026, 3, 13), "SYNTHETIC DEPOSIT", "400.00", "")],  # implies 750 CRC/USD
    )
    h.load(fx.bank_csv(usd_statement), usd, make_profile(h.factory, h.ws, fx.USD_BANK))
    assert h.transfers() == []


# --------------------------------------------------------------------------- discrepancy / missing


def test_wrong_closing_balance_is_a_discrepancy(h: Harness) -> None:
    bank = h.account("checking")
    wrong = fx.statement(
        fx.MARCH,
        "100.00",
        [(date(2026, 3, 3), "SYNTHETIC SHOP", "-20.00", "R1")],
        closing="90.00",  # correct would be 80.00
    )
    batch = h.load(fx.bank_csv(wrong), bank, make_profile(h.factory, h.ws, fx.USD_BANK))
    rec = batch["reconciliation"]
    assert batch["status"] == "discrepancy" and rec["status"] == "discrepancy"
    assert Decimal(rec["difference"]) == Decimal("10.00")
    assert Decimal(rec["expected_closing"]) == Decimal("80.00")
    view = h.account_reconciliation(bank)
    assert view["status"] == "discrepancy"
    closing = next(c for c in view["checkpoints"] if c["kind"] == "closing")
    assert Decimal(closing["difference"]) == Decimal("10.00")
    assert view["last_reconciled_date"] is None


def test_rejected_row_shows_as_unmatched_discrepancy(h: Harness) -> None:
    bank = h.account("checking")
    stmt = fx.statement(
        fx.MARCH,
        "100.00",
        [
            (date(2026, 3, 3), "SYNTHETIC SHOP", "-20.00", "R1"),
            (date(2026, 3, 4), "SYNTHETIC BANK FEE", "-2.50", "R2"),
        ],
    )
    parsed = h.imported(fx.bank_csv(stmt), bank, make_profile(h.factory, h.ws, fx.USD_BANK))
    batch = h.approve(parsed, decisions=[{"row_number": 8, "action": "reject"}])
    rec = batch["reconciliation"]
    assert rec["status"] == "discrepancy"
    assert Decimal(rec["difference"]) == Decimal("-2.50")  # the fee is missing from the ledger
    unmatched = [
        (u["row_number"], u["status"], Decimal(u["amount"])) for u in rec["unmatched_rows"]
    ]
    assert unmatched == [(8, "rejected", Decimal("-2.50"))]


def test_statement_without_balances_is_unverified(h: Harness) -> None:
    card = h.account("card")
    batch = h.load(card_csv(card_rows(1, 2)), card, make_profile(h.factory, h.ws, USD_CARD))
    rec = batch["reconciliation"]
    assert batch["status"] == "posted"  # never "reconciled" without balances
    assert rec["status"] == "unverified"
    assert set(rec["missing_inputs"]) == {"opening_balance", "closing_balance"}
    view = h.account_reconciliation(card)
    assert view["status"] == "unverified" and view["checkpoints"] == []
    assert "statement_balances" in view["missing_inputs"]


# --------------------------------------------------------------------------- ambiguity


def test_ambiguous_candidates_require_owner_choice(h: Harness) -> None:
    bank, card = h.account("checking"), h.account("card")
    h.load(
        fx.bank_csv(
            fx.statement(fx.MARCH, "1000.00", [(date(2026, 3, 10), "TRANSFER OUT", "-100.00", "")])
        ),
        bank,
        make_profile(h.factory, h.ws, fx.USD_BANK),
    )
    h.load(
        fx.card_csv(
            fx.statement(
                fx.MARCH,
                "300.00",
                [
                    (date(2026, 3, 11), "PAYMENT RECEIVED", "-100.00", ""),
                    (date(2026, 3, 12), "PAYMENT RECEIVED", "-100.00", ""),
                ],
            )
        ),
        card,
        make_profile(h.factory, h.ws, fx.USD_CARD_STATEMENT),
    )
    proposals = h.transfers()
    assert len(proposals) == 2
    assert all(p["ambiguous"] and p["requires_confirmation"] for p in proposals)
    assert all(p["status"] == "proposed" for p in proposals)  # nothing auto-confirmed
    assert proposals[0]["match_score"] >= proposals[1]["match_score"]

    best, other = proposals
    assert h.api.post(f"{V1}/transfers/{best['id']}/confirm").status_code == 200
    assert h.transfers() == []
    superseded = [x for x in h.transfers(status="rejected") if x["id"] == other["id"]]
    assert superseded and superseded[0]["rejected_reason"] == "superseded"
    late = h.api.post(f"{V1}/transfers/{other['id']}/confirm")
    assert late.status_code == 409 and late.json()["code"] == "transfer_match_rejected"


def test_reject_candidate_keeps_rows_booked(h: Harness) -> None:
    bank, savings = h.account("checking"), h.account("savings")
    profile = make_profile(h.factory, h.ws, fx.USD_BANK)
    h.load(
        fx.bank_csv(fx.statement(fx.MARCH, "500.00", [(date(2026, 3, 5), "OUT", "-50.00", "X1")])),
        bank,
        profile,
    )
    h.load(
        fx.bank_csv(fx.statement(fx.MARCH, "0.00", [(date(2026, 3, 5), "IN", "50.00", "X1")])),
        savings,
        profile,
    )
    (t,) = h.transfers()
    resp = h.api.post(f"{V1}/transfers/{t['id']}/reject")
    assert resp.status_code == 200 and resp.json()["status"] == "rejected"
    assert h.api.post(f"{V1}/transfers/{t['id']}/reject").status_code == 200  # idempotent
    assert h.transfers() == []
    assert h.balance(bank)[0] == Decimal("450.00")
    missing = h.api.post(f"{V1}/transfers/{uuid.uuid4()}/confirm")
    assert missing.status_code == 404


def test_reconciliation_routes_are_workspace_scoped(h: Harness) -> None:
    resp = h.api.get(f"{V1}/accounts/{uuid.uuid4()}/reconciliation")
    assert resp.status_code == 404


# --------------------------------------------------------------------------- backfill / re-anchor


def _live_openings(h: Harness, account: uuid.UUID) -> list[tuple[date, Decimal, uuid.UUID | None]]:
    """(date, native amount, fx_rate_id) of the account's posted (live) opening entries."""
    with transaction(h.factory) as s:
        rows = s.execute(
            select(JournalEntry.effective_date, Posting.signed_amount_native, Posting.fx_rate_id)
            .join(Posting, Posting.entry_id == JournalEntry.id)
            .where(
                JournalEntry.workspace_id == h.ws,
                JournalEntry.type == EntryType.OPENING_BALANCE,
                JournalEntry.status == EntryStatus.POSTED,
                Posting.account_id == account,
            )
        ).all()
        return [(d, Decimal(a), r) for d, a, r in rows]


def _stored_summary(h: Harness, batch_id: str) -> dict[str, Any]:
    with transaction(h.factory) as s:
        batch = s.get(ImportBatch, uuid.UUID(batch_id))
        assert batch is not None
        out: dict[str, Any] = batch.counters["reconciliation"]
        return out


def test_older_statement_after_newer_reanchors_without_double_counting(h: Harness) -> None:
    """Backfill: April approved first, then March. March's movements are not counted twice."""
    bank = h.account("checking")
    profile = make_profile(h.factory, h.ws, fx.USD_BANK)
    april = h.load(fx.bank_csv(fx.BANK_APRIL), bank, profile)
    assert april["status"] == "reconciled"
    assert _live_openings(h, bank) == [(date(2026, 3, 31), Decimal("4374.92"), None)]

    march = h.load(fx.bank_csv(fx.BANK_MARCH), bank, profile)
    rec = march["reconciliation"]
    assert march["status"] == "reconciled" and rec["status"] == "reconciled", rec
    assert _zero(rec["difference"]) and _zero(rec["ledger_difference"])
    assert rec["missing_inputs"] == []
    # The April anchor was reversed (not deleted) and replaced by March's opening on Feb 28.
    assert _live_openings(h, bank) == [(date(2026, 2, 28), Decimal("2000.00"), None)]
    summary = _stored_summary(h, march["id"])
    assert summary["replaced_opening_anchor_entry_id"]
    assert summary["opening_anchor_entry_id"]
    with transaction(h.factory) as s:
        old = s.get(JournalEntry, uuid.UUID(summary["replaced_opening_anchor_entry_id"]))
        assert old is not None and old.status == EntryStatus.REVERSED
        assert old.effective_date == date(2026, 3, 31)

    # Ledger = April closing, not April closing + March's net movement.
    assert h.balance(bank)[0] == Decimal("4274.92")
    assert h.get_import(april["id"])["reconciliation"]["status"] == "reconciled"
    view = h.account_reconciliation(bank)
    assert view["status"] == "reconciled", view
    assert len(view["checkpoints"]) == 4
    assert all(_zero(c["difference"]) for c in view["checkpoints"])
    assert view["last_reconciled_date"] == "2026-04-30"


def _crc_profile(h: Harness) -> uuid.UUID:
    return make_profile(h.factory, h.ws, fx.USD_BANK.model_copy(update={"fixed_currency": "CRC"}))


def test_backfill_without_anchor_rate_is_unverified_not_reconciled(h: Harness) -> None:
    """The old anchor cannot be replaced (no FX rate on/before the new anchor day): flagged."""
    crc = h.account("checking", "CRC")
    profile = _crc_profile(h)
    newer = fx.statement(
        (date(1990, 4, 1), date(1990, 4, 30)),
        "100000.00",
        [(date(1990, 4, 5), "SYNTHETIC SHOP", "-1000.00", "")],
    )
    older = fx.statement(
        (date(1990, 3, 1), date(1990, 3, 31)),
        "50000.00",
        [(date(1990, 3, 5), "SYNTHETIC DEPOSIT", "50000.00", "")],
    )
    april = h.load(
        fx.bank_csv(newer), crc, profile, fx_rate_id=str(_rate(h.factory, date(1990, 3, 31), "1"))
    )
    assert april["status"] == "reconciled", april["reconciliation"]

    march = h.load(
        fx.bank_csv(older), crc, profile, fx_rate_id=str(_rate(h.factory, date(1990, 3, 1), "1"))
    )
    rec = march["reconciliation"]
    assert march["status"] == "posted" and rec["status"] == "unverified", rec
    assert _zero(rec["difference"])  # the statement itself adds up
    assert "opening_anchor" in rec["missing_inputs"]
    assert _stored_summary(h, march["id"])["opening_anchor_issue"] == "opening_anchor_fx_rate"
    assert h.account_reconciliation(crc)["status"] != "reconciled"


def test_anchor_falls_back_to_reference_rate_before_the_anchor_day(h: Harness) -> None:
    """The approval rate is dated on the statement start (after the anchor day)."""
    crc = h.account("checking", "CRC")
    fallback = _rate(h.factory, date(1991, 1, 15), "1")
    approval = _rate(h.factory, date(1991, 2, 1), "1")
    stmt = fx.statement(
        (date(1991, 2, 1), date(1991, 2, 28)),
        "1000.00",
        [(date(1991, 2, 5), "SYNTHETIC SHOP", "-10.00", "")],
    )
    batch = h.load(fx.bank_csv(stmt), crc, _crc_profile(h), fx_rate_id=str(approval))
    assert batch["status"] == "reconciled", batch["reconciliation"]
    assert _live_openings(h, crc) == [(date(1991, 1, 31), Decimal("1000.00"), fallback)]
