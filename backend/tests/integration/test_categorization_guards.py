"""Categorizing must never move ledger legs that belong to a transfer or a trade (issue #33).

SYNTHETIC data only (``tests/support`` statement and IBKR fixtures).
"""

from __future__ import annotations

import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.db import transaction
from app.ingestion.models import SourceEvent
from app.ingestion.profile_service import create_profile_version
from app.ingestion.profiles import IbkrFlexProfileConfig
from app.intelligence.models import CategoryFeedback
from app.ledger.accounts import create_account, suspense_account
from app.ledger.domain import DraftEntry, DraftPosting
from app.ledger.enums import AccountSubtype, AccountType
from app.ledger.models import Account, EntrySource, JournalEntry, Posting
from app.ledger.service import correct_entry, reverse_entry
from app.ledger.transfers import confirm_transfer
from app.portfolio.models import CostLot
from tests.support import ibkr_fixtures as ibkr
from tests.support import reconciliation_fixtures as fx
from tests.support.imports import (
    drain,
    make_account,
    make_profile,
    upload,
)

pytestmark = pytest.mark.integration
V1 = "/api/v1"
REVIEW = f"{V1}/transactions/review"
LEDGER_CHECKS = Path(__file__).resolve().parents[2] / "scripts" / "ledger_checks.sql"

BANK_PAYMENT = "CARD PAYMENT"
CARD_PAYMENT = "PAYMENT RECEIVED PAY-0310 THANK YOU"
GROCERY = "SYNTHETIC GROCERY"


class Harness:
    def __init__(
        self,
        api: TestClient,
        factory: sessionmaker[Session],
        settings: Settings,
        ws: uuid.UUID,
    ) -> None:
        self.api, self.factory, self.settings, self.ws = api, factory, settings, ws

    # -- setup

    def _approve(self, code: int, body: dict[str, Any]) -> None:
        assert code == 201, body
        drain(self.factory, self.settings)
        batch = self.api.get(f"{V1}/imports/{body['id']}").json()
        resp = self.api.post(
            f"{V1}/imports/{batch['id']}/approve", json={"revision": batch["revision"]}
        )
        assert resp.status_code == 201, resp.json()

    def load_card_payment(self, *, confirm: bool = True) -> None:
        """Bank and card March statements; the 500 USD card payment is one transfer."""
        for card, data, config in (
            (False, fx.bank_csv(fx.BANK_MARCH), fx.USD_BANK),
            (True, fx.card_csv(fx.CARD_MARCH), fx.USD_CARD_STATEMENT),
        ):
            account = make_account(self.factory, self.ws, card=card)
            profile = make_profile(self.factory, self.ws, config)
            self._approve(*upload(self.api, data, account_id=account, profile_id=profile))
        if confirm:
            (match,) = self.api.get(f"{V1}/transfers").json()
            resp = self.api.post(f"{V1}/transfers/{match['id']}/confirm")
            assert resp.status_code == 200, resp.json()

    def load_broker(
        self, trades: list[tuple[str, dict[str, str]]], cash: list[tuple[str, dict[str, str]]]
    ) -> None:
        with transaction(self.factory) as s:
            profile = create_profile_version(
                s,
                workspace_id=self.ws,
                name="Synthetic IBKR Flex (events only)",
                configuration=IbkrFlexProfileConfig(
                    required_sections=("AccountInformation", "Trades", "CashTransactions")
                ),
            ).id
        report = ibkr.sections(trades=trades, cash_rows=cash, omit=("OpenPositions", "CashReport"))
        data = ibkr.render([(ibkr._stmt(), report)])
        resp = self.api.post(
            f"{V1}/imports",
            files={"file": ("synthetic.xml", data, "application/xml")},
            data={"profile_id": str(profile)},
        )
        self._approve(resp.status_code, resp.json())

    def recategorize_like_v010(self, event_id: uuid.UUID, account_id: uuid.UUID) -> None:
        """Reproduce the damage of the unguarded code: the counter leg moves to ``account_id``
        and loses its instrument and quantity."""
        with transaction(self.factory) as s:
            event = s.get(SourceEvent, event_id)
            assert event is not None
            entry = self.active_entry(s, event_id)
            correct_entry(
                s,
                self.ws,
                entry.id,
                idempotency_key=f"synthetic-damage:{entry.id}",
                reason_code="recategorized",
                replacement=DraftEntry(
                    effective_date=entry.effective_date,
                    type=entry.type,
                    postings=tuple(
                        DraftPosting(
                            p.account_id if p.account_id == event.account_id else account_id,
                            p.signed_amount_native,
                            p.currency,
                        )
                        for p in entry.postings
                    ),
                ),
            )

    # -- reads

    def active_entry(self, s: Session, event_id: uuid.UUID) -> JournalEntry:
        return s.scalars(
            select(JournalEntry)
            .join(EntrySource, EntrySource.entry_id == JournalEntry.id)
            .where(EntrySource.source_event_id == event_id, EntrySource.active.is_(True))
        ).one()

    def items(self, **params: Any) -> dict[str, dict[str, Any]]:
        resp = self.api.get(REVIEW, params=params)
        assert resp.status_code == 200, resp.json()
        return {i["description"] or i["event_id"]: i for i in resp.json()["items"]}

    def category(self, path: str) -> str:
        return next(c["id"] for c in self.api.get(f"{V1}/categories").json() if c["path"] == path)

    def categorize(self, item: dict[str, Any], path: str) -> tuple[int, dict[str, Any]]:
        resp = self.api.post(
            f"{REVIEW}/{item['event_id']}/category", json={"category_id": self.category(path)}
        )
        return resp.status_code, resp.json()

    def apply(self, **body: Any) -> dict[str, Any]:
        resp = self.api.post(f"{REVIEW}/apply-suggestions", json=body)
        assert resp.status_code == 200, resp.json()
        out: dict[str, Any] = resp.json()
        return out

    def balance(self, subtype: AccountSubtype) -> tuple[Decimal, Decimal]:
        """(native amount, instrument quantity) over every posting of the subtype."""
        with transaction(self.factory) as s:
            amount, quantity = s.execute(
                select(
                    func.coalesce(func.sum(Posting.signed_amount_native), 0),
                    func.coalesce(func.sum(Posting.signed_quantity), 0),
                )
                .join(Account, Account.id == Posting.account_id)
                .where(Posting.workspace_id == self.ws, Account.subtype == subtype)
            ).one()
            return Decimal(amount), Decimal(quantity)

    def feedback_count(self) -> int:
        with transaction(self.factory) as s:
            return int(
                s.scalar(
                    select(func.count())
                    .select_from(CategoryFeedback)
                    .where(CategoryFeedback.workspace_id == self.ws)
                )
                or 0
            )

    def ledger_checks(self) -> list[tuple[str, Decimal | None, Decimal | None]]:
        with transaction(self.factory) as s:
            rows = s.execute(text(LEDGER_CHECKS.read_text(encoding="utf-8"))).mappings()
            return sorted(
                (r["check_name"], r["expected"], r["actual"])
                for r in rows
                if r["workspace_id"] == self.ws
            )


@pytest.fixture
def h(
    api: TestClient, session_factory: sessionmaker[Session], settings_db: Settings, ws: uuid.UUID
) -> Harness:
    return Harness(api, session_factory, settings_db, ws)


def _buy(commission: str = "0") -> tuple[str, dict[str, str]]:
    return ibkr.trade(
        "5000001", "SYNA", "BUY", "10", "100", "-1000", commission, "20260406", "20260408"
    )


# --------------------------------------------------------------------------- confirmed transfers


@pytest.mark.parametrize("leg", [BANK_PAYMENT, CARD_PAYMENT])
@pytest.mark.parametrize("path", ["Transfers / Card payment", "Living / Dining"])
def test_confirmed_transfer_leg_cannot_be_categorized(h: Harness, leg: str, path: str) -> None:
    h.load_card_payment()
    before = h.items()[leg]
    assert before["transfer_status"] == "confirmed"

    code, body = h.categorize(before, path)

    assert h.balance(AccountSubtype.TRANSFER_CLEARING)[0] == 0
    assert code == 409 and body["code"] == "event_in_confirmed_transfer"
    after = h.items()[leg]
    assert after["entry_id"] == before["entry_id"] and after["category_id"] is None
    assert h.feedback_count() == 0


def test_bulk_apply_leaves_confirmed_transfers_alone(h: Harness) -> None:
    h.load_card_payment()
    before = h.items()
    pending = h.items(uncategorized="true")
    assert GROCERY in pending
    assert BANK_PAYMENT not in pending and CARD_PAYMENT not in pending
    # No suggestion either: the UI would offer to accept something the API refuses.
    assert before[BANK_PAYMENT]["suggestion"] is None

    legs = {before[d]["event_id"] for d in (BANK_PAYMENT, CARD_PAYMENT)}
    assert h.apply(event_ids=sorted(legs))["applied"] == []
    applied = {a["event_id"] for a in h.apply()["applied"]}

    assert h.balance(AccountSubtype.TRANSFER_CLEARING)[0] == 0
    assert before[GROCERY]["event_id"] in applied and not applied & legs
    after = h.items()
    assert all(after[d]["entry_id"] == before[d]["entry_id"] for d in (BANK_PAYMENT, CARD_PAYMENT))
    assert h.ledger_checks() == []


def test_proposed_transfer_can_still_be_categorized_and_then_confirmed(h: Harness) -> None:
    h.load_card_payment(confirm=False)
    item = h.items(uncategorized="true")[BANK_PAYMENT]
    assert item["transfer_status"] == "proposed" and item["suggestion"] is not None
    code, body = h.categorize(item, "Transfers / Card payment")
    assert code == 200, body

    (match,) = h.api.get(f"{V1}/transfers").json()
    assert h.api.post(f"{V1}/transfers/{match['id']}/confirm").status_code == 200
    assert h.balance(AccountSubtype.TRANSFER_CLEARING)[0] == 0
    assert h.ledger_checks() == []


def test_categorizing_waits_for_a_transfer_that_is_being_confirmed(h: Harness) -> None:
    """The refusal must be decided after the row lock, not from what was there before it."""
    h.load_card_payment(confirm=False)
    item = h.items()[BANK_PAYMENT]
    assert item["can_categorize"] is True
    category = h.category("Living / Dining")
    (match,) = h.api.get(f"{V1}/transfers").json()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction(h.factory) as s:
            confirm_transfer(s, h.ws, uuid.UUID(match["id"]))
            pid = s.scalar(select(func.pg_backend_pid()))
            request = pool.submit(
                h.api.post,
                f"{REVIEW}/{item['event_id']}/category",
                json={"category_id": category},
            )
            deadline = time.monotonic() + 30
            blocked = text(
                "SELECT count(*) FROM pg_stat_activity WHERE :pid = ANY(pg_blocking_pids(pid))"
            )
            while True:
                with h.factory() as watcher:  # pg_stat_activity is frozen inside a transaction
                    if watcher.scalar(blocked, {"pid": pid}):
                        break
                assert not request.done() and time.monotonic() < deadline, "it did not wait"
                time.sleep(0.02)
        resp = request.result(timeout=30)

    assert resp.status_code == 409, resp.json()
    after = h.items()[BANK_PAYMENT]
    assert after["category_id"] is None and after["can_categorize"] is False
    assert h.balance(AccountSubtype.TRANSFER_CLEARING)[0] == 0
    assert h.feedback_count() == 0


# --------------------------------------------------------------------------- broker events


def test_share_purchase_cannot_be_categorized(h: Harness) -> None:
    h.load_broker([_buy()], [])
    (trade,) = h.items().values()
    held = (Decimal(1000), Decimal(10))
    assert h.balance(AccountSubtype.BROKER_SECURITY) == held

    code, body = h.categorize(trade, "Living / Shopping")

    assert h.balance(AccountSubtype.BROKER_SECURITY) == held
    assert code == 409 and body["code"] == "event_not_categorizable"
    assert h.items(uncategorized="true") == {}
    assert h.apply() == {"applied": [], "skipped": 0}
    with transaction(h.factory) as s:
        lot = s.scalars(select(CostLot).where(CostLot.workspace_id == h.ws)).one()
        assert lot.remaining_quantity == 10
    assert h.ledger_checks() == []


def test_broker_cash_keeps_the_account_chosen_by_its_kind(h: Harness) -> None:
    """The withholding tax text matches the DIVIDEND keyword: bulk apply must not turn the tax
    into income, nor a deposit (an external contribution) into anything else."""
    h.load_broker(
        [],
        [
            ibkr.cash("7000001", "Deposits/Withdrawals", "5000", "20260401", "SYNTHETIC TRANSFER"),
            ibkr.cash("7000003", "Dividends", "4", "20260415", "SYNA CASH DIVIDEND", "SYNA"),
            ibkr.cash(
                "7000004", "Withholding Tax", "-0.60", "20260415", "SYNA CASH DIVIDEND TAX", "SYNA"
            ),
        ],
    )
    assert len(h.items()) == 3 and h.items(uncategorized="true") == {}
    assert h.apply() == {"applied": [], "skipped": 0}
    for item in h.items().values():
        code, body = h.categorize(item, "Income / Salary")
        assert code == 409 and body["code"] == "event_not_categorizable"
    assert h.balance(AccountSubtype.TAXES)[0] == Decimal("0.60")
    assert h.balance(AccountSubtype.INVESTMENT_INCOME)[0] == Decimal(-4)
    assert h.balance(AccountSubtype.SUSPENSE)[0] == Decimal(-5000)


# --------------------------------------------------------------------------- entry shapes


def _correct(h: Harness, item: dict[str, Any], *legs: tuple[uuid.UUID, str]) -> None:
    """Owner correction of a bank row: same bank leg, new counter legs."""
    with transaction(h.factory) as s:
        entry = h.active_entry(s, uuid.UUID(item["event_id"]))
        own = next(p for p in entry.postings if str(p.account_id) == item["account_id"])
        correct_entry(
            s,
            h.ws,
            entry.id,
            idempotency_key=f"synthetic-correction:{entry.id}",
            reason_code="owner_correction",
            replacement=DraftEntry(
                effective_date=entry.effective_date,
                type=entry.type,
                postings=(
                    DraftPosting(own.account_id, own.signed_amount_native, own.currency),
                    *(DraftPosting(a, Decimal(v), own.currency) for a, v in legs),
                ),
            ),
        )


def test_bulk_apply_skips_and_counts_a_multi_leg_entry(h: Harness) -> None:
    h.load_card_payment()
    grocery = h.items()[GROCERY]
    with transaction(h.factory) as s:
        suspense = suspense_account(s, h.ws, "USD").id
    _correct(h, grocery, (suspense, "100.00"), (suspense, "20.50"))
    split = h.items()[GROCERY]
    pending = h.items(uncategorized="true")
    assert GROCERY not in pending  # nobody can categorize it there
    without_suggestion = sum(1 for i in pending.values() if i["suggestion"] is None)

    result = h.apply()

    applied = {a["event_id"] for a in result["applied"]}
    assert applied and split["event_id"] not in applied
    assert result["skipped"] == without_suggestion + 1
    assert h.items()[GROCERY]["entry_id"] == split["entry_id"]
    code, body = h.categorize(split, "Living / Groceries")
    assert code == 409 and body["code"] == "unsupported_entry_shape"
    assert h.balance(AccountSubtype.TRANSFER_CLEARING)[0] == 0


def test_counter_leg_on_an_owner_account_is_not_moved(h: Harness) -> None:
    """A bank row corrected into a direct move to savings: the savings balance must stay."""
    h.load_card_payment()
    with transaction(h.factory) as s:
        savings = create_account(
            s,
            h.ws,
            label="Synthetic savings",
            type=AccountType.ASSET,
            subtype=AccountSubtype.SAVINGS,
            currency="USD",
            actor="test",
        ).id
    _correct(h, h.items()[GROCERY], (savings, "120.50"))
    item = h.items()[GROCERY]

    assert GROCERY not in h.items(uncategorized="true")
    h.apply()
    code, body = h.categorize(item, "Living / Groceries")
    assert code == 409 and body["code"] == "event_not_categorizable"
    assert h.balance(AccountSubtype.SAVINGS)[0] == Decimal("120.50")


def test_the_list_says_what_the_api_refuses_and_why(h: Harness) -> None:
    """One transaction of every kind: the list and the refusal must always agree."""
    h.load_card_payment()
    h.load_broker(
        [_buy()], [ibkr.cash("7000003", "Dividends", "4", "20260415", "SYNA DIVIDEND", "SYNA")]
    )
    rows = [
        i
        for i in h.items(uncategorized="true").values()
        if i["description"] != GROCERY and i["account_subtype"] == "checking"
    ]
    to_savings, reversed_row = rows[0], rows[1]
    with transaction(h.factory) as s:
        suspense = suspense_account(s, h.ws, "USD").id
        savings = create_account(
            s,
            h.ws,
            label="Synthetic savings",
            type=AccountType.ASSET,
            subtype=AccountSubtype.SAVINGS,
            currency="USD",
            actor="test",
        ).id
        reverse_entry(s, h.ws, uuid.UUID(reversed_row["entry_id"]))
    _correct(h, h.items()[GROCERY], (suspense, "100.00"), (suspense, "20.50"))
    _correct(h, to_savings, (savings, str(-Decimal(to_savings["amount"]))))

    seen: Counter[str] = Counter()
    pending = {i["event_id"] for i in h.items(uncategorized="true", limit=200).values()}
    for item in h.items(limit=200).values():
        needs_review = item["review_status"] in ("uncategorized", "suggested")
        code, body = h.categorize(item, "Living / Shopping")
        assert item["can_categorize"] is (code == 200), item
        assert (item["event_id"] in pending) is (code == 200), item
        if code == 200:
            assert item["cannot_categorize_reason"] is None and needs_review
        else:
            assert code == 409 and item["cannot_categorize_reason"] == body["message"]
            assert not needs_review
        seen[body.get("code", "categorized")] += 1

    assert seen.pop("categorized") > 0
    assert seen == {
        "event_in_confirmed_transfer": 2,
        "event_not_booked": 1,
        "event_not_categorizable": 3,  # the trade, the dividend and the move to savings
        "unsupported_entry_shape": 1,
    }


# --------------------------------------------------------------------------- finding old damage


def test_ledger_checks_find_entries_damaged_before_the_guard(h: Harness) -> None:
    h.load_card_payment()
    h.load_broker([_buy()], [])
    assert h.ledger_checks() == []
    items = h.items()
    with transaction(h.factory) as s:
        suspense = suspense_account(s, h.ws, "USD").id

    h.recategorize_like_v010(uuid.UUID(items[BANK_PAYMENT]["event_id"]), suspense)
    assert h.ledger_checks() == [
        ("confirmed_transfer_leg_moved", None, None),
        ("transfer_clearing_not_zero", Decimal(0), Decimal(-500)),
    ]
    # With both legs moved the clearing balance is zero again; the legs are still reported.
    h.recategorize_like_v010(uuid.UUID(items[CARD_PAYMENT]["event_id"]), suspense)
    assert h.ledger_checks() == [("confirmed_transfer_leg_moved", None, None)] * 2

    trade = next(i for i in items.values() if i["account_subtype"] == "broker_cash")
    h.recategorize_like_v010(uuid.UUID(trade["event_id"]), suspense)
    assert ("open_lots_differ_from_ledger", Decimal(10), Decimal(0)) in h.ledger_checks()
