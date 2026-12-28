"""Which postings and bookings every reader of the ledger counts (issue #54). SYNTHETIC data only.

Except for the last section, the tests go through the readers (finance snapshot, valuation, net
worth, performance, statement and broker reconciliation, transfers, categorization), not through
the shared queries, so they hold whatever those readers use inside.

One ledger, all in March 2026, USD:

* 02: salary 1000 into the bank account; 05: 600 from the bank to the broker;
* 10: buy 4 units for 200, reversed by an entry dated 20; 12: buy 1 unit for 50;
* 15: 30 into a second broker account, reversed the same day; 31: salary 7;
* a draft dated 03 and the same kind of activity in another workspace, which never count.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import Engine, event, select
from sqlalchemy.orm import Session, sessionmaker

from app.auth.service import utcnow
from app.core.db import transaction
from app.core.errors import AppError
from app.core.workspaces import create_workspace
from app.finance.networth import net_worth_report
from app.finance.repository import load_snapshot
from app.ingestion.account_reconciliation import account_reconciliation
from app.ingestion.enums import ImportStage
from app.ingestion.models import ImportBatch, SourceEvent, SourceFile
from app.ingestion.reconciliation import compute_batch_reconciliation, current_opening_anchor
from app.intelligence.categorization.categories import create_category
from app.intelligence.categorization.categorizing import categorize_event
from app.intelligence.categorization.review import ReviewFilters, ReviewItem, review_items
from app.ledger import queries
from app.ledger.accounts import create_account, suspense_account
from app.ledger.domain import DraftEntry, DraftPosting, SourceLink
from app.ledger.enums import (
    AccountSubtype,
    AccountType,
    EntrySourceRole,
    EntryStatus,
    EntryType,
    FlowGroup,
    TransferMatchStatus,
)
from app.ledger.models import Account, BalanceSnapshot, JournalEntry, Posting, TransferMatch
from app.ledger.opening_balances import post_opening_balance
from app.ledger.service import post_entry, reverse_entry
from app.ledger.transfers import confirm_transfer
from app.portfolio.analytics.flows import EntryLeg, EntryLegs
from app.portfolio.analytics.service import load_entries
from app.portfolio.broker_import import approve_broker_batch
from app.portfolio.valuation_service import gather_inputs
from tests.support.api import assert_app_error
from tests.support.ledger_db import Chart, build_chart

pytestmark = pytest.mark.integration

Factory = sessionmaker[Session]
BROKER_ALIAS = "synthetic-broker"


def _day(day: int) -> date:
    return date(2026, 3, day)


def _move(
    debit: uuid.UUID, credit: uuid.UUID, amount: str, day: int, **kw: Any
) -> tuple[DraftPosting, DraftPosting, date]:
    value = Decimal(amount)
    return DraftPosting(debit, value, "USD", **kw), DraftPosting(credit, -value, "USD"), _day(day)


def _post(s: Session, ws: uuid.UUID, move: tuple[DraftPosting, DraftPosting, date]) -> uuid.UUID:
    debit, credit, day = move
    kind = EntryType.TRADE if debit.instrument_id else EntryType.STANDARD
    return post_entry(s, ws, DraftEntry(day, (debit, credit), type=kind)).entry.id


def _draft(s: Session, chart: Chart) -> None:
    """A draft entry that would change every balance and quantity if it counted."""
    entry = JournalEntry(
        workspace_id=chart.workspace_id,
        effective_date=_day(3),
        type=EntryType.STANDARD,
        status=EntryStatus.DRAFT,
        policy_version="test",
    )
    s.add(entry)
    s.flush()
    for account, amount, quantity in (
        ("cash", 9999, None),
        ("broker_cash", 9999, None),
        ("security", 9999, 99),
        ("income", -29997, None),
    ):
        s.add(
            Posting(
                workspace_id=chart.workspace_id,
                entry_id=entry.id,
                account_id=chart[account],
                signed_amount_native=Decimal(amount),
                currency="USD",
                signed_amount_book=Decimal(amount),
                book_currency="USD",
                rate_used=Decimal(1),
                instrument_id=chart.instrument_id if quantity else None,
                signed_quantity=Decimal(quantity) if quantity else None,
            )
        )


def _broker_cash(s: Session, ws: uuid.UUID, label: str) -> uuid.UUID:
    return create_account(
        s,
        ws,
        label=label,
        type=AccountType.ASSET,
        subtype=AccountSubtype.BROKER_CASH,
        currency="USD",
        actor="test",
    ).id


@dataclass(frozen=True)
class Books:
    chart: Chart
    netted: uuid.UUID  # broker cash whose only entry was reversed
    unused: uuid.UUID  # broker cash without postings

    @property
    def ws(self) -> uuid.UUID:
        return self.chart.workspace_id


@pytest.fixture
def books(session_factory: Factory, ws: uuid.UUID) -> Books:
    chart = build_chart(session_factory, ws)
    with transaction(session_factory) as s:
        s.get_one(Account, chart["broker_cash"]).institution_alias = BROKER_ALIAS
        netted = _broker_cash(s, ws, "Synthetic netted broker cash")
        unused = _broker_cash(s, ws, "Synthetic unused broker cash")
        units = {"instrument_id": chart.instrument_id}
        _post(s, ws, _move(chart["cash"], chart["income"], "1000", 2))
        _post(s, ws, _move(chart["broker_cash"], chart["cash"], "600", 5))
        wrong = _move(
            chart["security"], chart["broker_cash"], "200", 10, quantity=Decimal(4), **units
        )
        reverse_entry(s, ws, _post(s, ws, wrong), effective_date=_day(20))
        buy = _move(chart["security"], chart["broker_cash"], "50", 12, quantity=Decimal(1), **units)
        _post(s, ws, buy)
        reverse_entry(s, ws, _post(s, ws, _move(netted, chart["cash"], "30", 15)))
        _post(s, ws, _move(chart["cash"], chart["income"], "7", 31))
        _draft(s, chart)
        other = create_workspace(s, name="Synthetic other workspace").id
    foreign = build_chart(session_factory, other)
    with transaction(session_factory) as s:
        _post(s, other, _move(foreign["cash"], foreign["income"], "5555", 2))
        _post(s, other, _move(foreign["broker_cash"], foreign["cash"], "4444", 5))
    return Books(chart, netted, unused)


# --------------------------------------------------------------------------- balances


@pytest.mark.parametrize(
    ("day", "cash", "broker_cash", "quantity"),
    [
        (1, None, None, None),
        (2, "1000", None, None),
        (5, "400", "600", None),
        (10, "400", "400", "4"),
        (12, "400", "350", "5"),
        (19, "400", "350", "5"),  # the reversed purchase counts until its reversal is dated
        (20, "400", "550", "1"),
        (31, "407", "550", "1"),
    ],
)
def test_valuation_and_net_worth_balances_through_a_day(
    session_factory: Factory,
    books: Books,
    day: int,
    cash: str | None,
    broker_cash: str | None,
    quantity: str | None,
) -> None:
    chart = books.chart
    with session_factory() as s:
        inputs = gather_inputs(s, books.ws, _day(day), "USD")
        snapshot = load_snapshot(
            s, books.ws, book_currency="USD", end=_day(day), report_currency="USD"
        )
    worth = net_worth_report(snapshot, as_of=_day(day), report_currency="USD")
    balances = {c.account_id: c.balance for c in inputs.cash}
    # An account without postings is left out; one whose postings net out stays, at zero.
    assert books.unused not in balances
    assert balances.get(books.netted) == (Decimal(0) if day >= 15 else None)
    assert balances.get(chart["broker_cash"]) == (Decimal(broker_cash) if broker_cash else None)
    assert {(p.account_id, p.instrument_id): p.ledger_quantity for p in inputs.positions} == (
        {(chart["security"], chart.instrument_id): Decimal(quantity)} if quantity else {}
    )
    sums = {i.account_id: i.movement_sum for i in worth.items}
    assert sums.get(chart["cash"]) == (Decimal(cash) if cash else None)
    assert {a: b for a, b in sums.items() if a in balances} == balances  # the same broker cash


def _source_file(s: Session, ws: uuid.UUID) -> uuid.UUID:
    row = SourceFile(
        workspace_id=ws,
        source_type="csv",
        content_sha256=uuid.uuid4().hex * 2,
        encrypted_blob_ref="synthetic",
        byte_size=1,
    )
    s.add(row)
    s.flush()
    return row.id


def test_opening_checkpoint_excludes_its_day_and_closing_includes_it(
    session_factory: Factory, books: Books
) -> None:
    chart = books.chart
    with transaction(session_factory) as s:
        file_id = _source_file(s, books.ws)
        for account, kind, day in (
            (chart["cash"], "opening", 2),
            (chart["cash"], "closing", 2),
            (chart["cash"], "opening", 31),
            (chart["cash"], "closing", 31),
            (chart["broker_cash"], "opening", 20),
            (chart["broker_cash"], "closing", 20),
            (books.unused, "closing", 31),
        ):
            s.add(
                BalanceSnapshot(
                    workspace_id=books.ws,
                    account_id=account,
                    as_of_date=_day(day),
                    kind=kind,
                    signed_amount_native=Decimal(1),
                    currency="USD",
                    source_file_id=file_id,
                )
            )
    with session_factory() as s:

        def check(account: uuid.UUID) -> tuple[list[tuple[int, str, Decimal]], str]:
            result = account_reconciliation(s, books.ws, s.get_one(Account, account))
            points = [(c.as_of_date.day, c.kind, c.ledger_balance) for c in result.checkpoints]
            return points, str(result.ledger_balance)

        assert check(chart["cash"]) == (
            [(2, "opening", 0), (2, "closing", 1000), (31, "opening", 400), (31, "closing", 407)],
            "407.00000000",
        )
        assert check(chart["broker_cash"]) == (
            [(20, "opening", 350), (20, "closing", 550)],
            "550.00000000",
        )
        # The single-account balance is 0, not absent, without postings (and when they net out).
        assert check(books.unused) == ([(31, "closing", 0)], "0")
        assert check(books.netted) == ([], "0")


def _batch(s: Session, ws: uuid.UUID, account: uuid.UUID | None, counters: Any) -> ImportBatch:
    batch = ImportBatch(
        workspace_id=ws,
        file_id=_source_file(s, ws),
        account_id=account,
        parser_version="synthetic",
        status=ImportStage.POSTED,
        counters=counters,
    )
    s.add(batch)
    s.flush()
    return batch


@pytest.mark.parametrize(
    ("account", "start", "missing"),
    [
        ("cash", 2, True),  # only the first day itself has a posting
        ("cash", 3, False),
        ("security", 10, True),  # a draft dated before is no history
        ("security", 11, False),  # a reversed entry is
    ],
)
def test_statement_check_needs_history_before_its_first_day(
    session_factory: Factory, books: Books, account: str, start: int, missing: bool
) -> None:
    balances = {
        "opening": {"amount": "5", "currency": "USD", "as_of": _day(start).isoformat()},
        "closing": {"amount": "5", "currency": "USD", "as_of": _day(31).isoformat()},
    }
    with transaction(session_factory) as s:
        batch = _batch(s, books.ws, books.chart[account], {"statement_balances": balances})
        result = compute_batch_reconciliation(s, batch)
    ledger = {"cash": Decimal(407), "security": Decimal(50)}[account]
    assert result.ledger_closing == (None if missing else ledger)
    assert ("opening_anchor" in result.missing_inputs) is missing


@pytest.mark.parametrize(
    ("closing_day", "computed"),
    [(19, "350"), (20, "550"), (None, "550")],  # an undated closing balance has no cutoff
)
def test_broker_cash_check_through_the_closing_date(
    session_factory: Factory,
    books: Books,
    closing_day: int | None,
    computed: str,
) -> None:
    closing = {
        "kind": "closing",
        "as_of": _day(closing_day).isoformat() if closing_day else None,
        "amount": "350",
        "currency": "USD",
        "account_alias": BROKER_ALIAS,
    }
    broker = {
        "accounts": [],
        "instruments": [],
        "positions": [],
        "issues": [],
        "sections_reported": ["CashReport"],
        "period_end": _day(12).isoformat(),
    }
    # The second currency has no account yet: it is created, and its ledger balance is 0.
    balances = [closing, {**closing, "currency": "CRC", "amount": "0"}]
    with transaction(session_factory) as s:
        batch = _batch(s, books.ws, None, {"broker": {**broker, "balances": balances}})
        outcome = approve_broker_batch(s, batch, [], {}, fx_rate_id=None, actor="test")
        colones, dollar = outcome.reconciliation["items"]
    assert (Decimal(dollar["computed"]), dollar["status"]) == (
        Decimal(computed),
        "matched" if computed == "350" else "discrepancy",
    )
    assert (Decimal(colones["computed"]), colones["status"]) == (0, "matched")


# --------------------------------------------------------------------------- posting lists


def test_finance_snapshot_includes_both_ends_and_both_sides_of_a_reversal(
    session_factory: Factory, books: Books
) -> None:
    chart = books.chart

    def rows(start: int | None, end: int, account: uuid.UUID) -> list[tuple[int, Decimal, bool]]:
        with session_factory() as s:
            snapshot = load_snapshot(
                s,
                books.ws,
                book_currency="USD",
                report_currency="USD",
                start=_day(start) if start else None,
                end=_day(end),
            )
        return [
            (p.effective_date.day, p.amount_native, p.is_reversal)
            for p in snapshot.postings
            if p.account_id == account
        ]

    assert rows(None, 30, chart["cash"])[:2] == [(2, 1000, False), (5, -600, False)]
    assert rows(2, 31, chart["income"]) == [(2, -1000, False), (31, -7, False)]
    assert rows(3, 30, chart["income"]) == []
    assert rows(10, 20, chart["security"]) == [(10, 200, False), (12, 50, False), (20, -200, True)]
    assert rows(11, 19, chart["security"]) == [(12, 50, False)]


def test_performance_entries_exclude_the_start_day_and_include_the_end_day(
    session_factory: Factory, books: Books
) -> None:
    def days(start: int, end: int) -> list[tuple[int, int, bool]]:
        with session_factory() as s:
            entries = load_entries(s, books.ws, _day(start), _day(end))
        return [(e.effective_date.day, len(e.legs), e.reversal_of is not None) for e in entries]

    # The salaries never touch the portfolio; every other entry comes with all its legs.
    assert sorted(days(1, 31)) == [
        (5, 2, False),
        (10, 2, False),
        (12, 2, False),
        (15, 2, False),
        (15, 2, True),
        (20, 2, True),
    ]
    assert days(5, 10) == [(10, 2, False)]
    assert days(12, 14) == []
    assert days(19, 20) == [(20, 2, True)]


def test_performance_entries_in_full(session_factory: Factory, books: Books) -> None:
    """Every field the flow classification and the performance manifest hash read."""
    ws, chart = books.ws, books.chart
    with transaction(session_factory) as s:
        legs = (
            DraftPosting(chart["broker_cash"], Decimal("18"), "USD"),
            DraftPosting(chart["fee"], Decimal("2"), "USD"),
            DraftPosting(chart["invest_income"], Decimal("-20"), "USD"),
        )
        post_entry(s, ws, DraftEntry(_day(25), legs, type=EntryType.INCOME))
    with session_factory() as s:
        entries = load_entries(s, ws, _day(1), _day(31))
        posted = s.scalars(
            select(JournalEntry).where(
                JournalEntry.workspace_id == ws, JournalEntry.status != EntryStatus.DRAFT
            )
        ).all()
        postings = {
            e.id: s.scalars(
                select(Posting).where(Posting.entry_id == e.id).order_by(Posting.id)
            ).all()
            for e in posted
        }

    roles = {
        chart["cash"]: "balance_sheet",
        chart["broker_cash"]: "portfolio_cash",
        books.netted: "portfolio_cash",
        chart["security"]: "portfolio_security",
        chart["fee"]: "income_expense",
        chart["invest_income"]: "income_expense",
    }
    touching = [
        e
        for e in posted
        if any(roles.get(p.account_id, "").startswith("portfolio") for p in postings[e.id])
    ]
    assert len(touching) == 7
    assert entries == [
        EntryLegs(
            e.id,
            e.effective_date,
            tuple(
                EntryLeg(p.account_id, roles[p.account_id], p.currency, p.signed_amount_native)
                for p in postings[e.id]
            ),
            e.reversal_of,
        )
        for e in sorted(touching, key=lambda e: (e.effective_date, e.id))
    ]
    (dividend,) = [e for e in entries if e.effective_date == _day(25)]
    assert sorted((x.role, str(x.amount)) for x in dividend.legs) == [
        ("income_expense", "-20.00000000"),
        ("income_expense", "2.00000000"),
        ("portfolio_cash", "18.00000000"),
    ]


def test_opening_anchor_must_be_posted(session_factory: Factory, books: Books) -> None:
    ws, cash = books.ws, books.chart["cash"]
    with transaction(session_factory) as s:
        assert current_opening_anchor(s, ws, cash) is None
        account = s.get_one(Account, cash)
        entry = post_opening_balance(s, ws, account, balance=Decimal(5), effective_date=_day(1))
        anchor = current_opening_anchor(s, ws, cash)
        assert anchor is not None and anchor.id == entry.id
        reverse_entry(s, ws, entry.id)
        assert current_opening_anchor(s, ws, cash) is None


# --------------------------------------------------------------------------- active bookings


def _event(s: Session, ws: uuid.UUID, account: uuid.UUID, amount: str) -> uuid.UUID:
    row = SourceEvent(
        workspace_id=ws,
        account_id=account,
        source_namespace="synthetic",
        row_fingerprint=uuid.uuid4().hex,
        booked_date=_day(25),
        event_type="cash_transaction",
        canonical_payload={"amount": amount, "currency": "USD", "description": "SYNTHETIC ROW"},
    )
    s.add(row)
    s.flush()
    return row.id


def _book(
    s: Session,
    ws: uuid.UUID,
    account: uuid.UUID,
    amount: str,
    event_id: uuid.UUID,
    role: EntrySourceRole = EntrySourceRole.PRIMARY,
) -> uuid.UUID:
    value = Decimal(amount)
    counter = suspense_account(s, ws, "USD").id
    postings = (DraftPosting(account, value, "USD"), DraftPosting(counter, -value, "USD"))
    draft = DraftEntry(_day(25), postings, sources=(SourceLink(event_id, role),))
    return post_entry(s, ws, draft).entry.id


@contextmanager
def _locks(engine: Engine) -> Iterator[list[str]]:
    """Collect the ``SELECT ... FOR UPDATE`` statements that read ``entry_source``."""
    seen: list[str] = []

    def record(_c: Any, _cur: Any, statement: str, *_: Any) -> None:
        if "FROM private.entry_source" in statement and "FOR UPDATE" in statement:
            seen.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", record)


def _review(s: Session, ws: uuid.UUID, event_id: uuid.UUID) -> ReviewItem:
    (item,), _ = review_items(s, ws, ReviewFilters(event_ids=(event_id,)))
    return item


@pytest.mark.parametrize("state", ["unbooked", "split", "reversed"])
def test_event_without_an_active_booking(
    session_factory: Factory, books: Books, state: str
) -> None:
    """No link, only a split link or only a reversed entry: the event counts as not booked."""
    ws, cash, card = books.ws, books.chart["cash"], books.chart["card"]
    with transaction(session_factory) as s:
        out, into = _event(s, ws, cash, "-40"), _event(s, ws, card, "40")
        _book(s, ws, card, "40", into)
        if state == "split":
            _book(s, ws, cash, "-40", out, EntrySourceRole.SPLIT)
        elif state == "reversed":
            reverse_entry(s, ws, _book(s, ws, cash, "-40", out))
        match = TransferMatch(
            workspace_id=ws,
            event_a=out,
            event_b=into,
            match_score=Decimal(1),
            status=TransferMatchStatus.PROPOSED,
        )
        s.add(match)
        s.flush()
        match_id = match.id
        category = create_category(
            s, ws, name="Synthetic", parent_id=None, flow_group=FlowGroup.CONSUMPTION
        ).id
        assert _review(s, ws, out).entry_id is None

    with pytest.raises(AppError) as exc, transaction(session_factory) as s:
        confirm_transfer(s, ws, match_id)
    assert_app_error(
        exc.value, 409, "event_not_booked", "A transfer leg is not booked in the ledger."
    )
    with pytest.raises(AppError) as exc, transaction(session_factory) as s:
        categorize_event(s, ws, out, category)
    assert_app_error(
        exc.value, 409, "event_not_booked", "The transaction has no active journal entry."
    )
    with transaction(session_factory) as s:  # so it may be booked
        entry = _book(s, ws, cash, "-40", out)
        assert _review(s, ws, out).entry_id == entry


def test_a_leg_of_a_confirmed_transfer_cannot_be_confirmed_again(
    session_factory: Factory, books: Books
) -> None:
    ws, cash, card = books.ws, books.chart["cash"], books.chart["card"]
    with transaction(session_factory) as s:
        out = _event(s, ws, cash, "-40")
        done, other = (
            TransferMatch(
                workspace_id=ws,
                event_a=out,
                event_b=_event(s, ws, card, "40"),
                match_score=Decimal(1),
                status=status,
                confirmed_at=confirmed_at,
            )
            for status, confirmed_at in (
                (TransferMatchStatus.CONFIRMED, utcnow()),
                (TransferMatchStatus.PROPOSED, None),
            )
        )
        s.add_all([done, other])
        s.flush()
        match_id = other.id
    with pytest.raises(AppError) as exc, transaction(session_factory) as s:
        confirm_transfer(s, ws, match_id)
    assert_app_error(
        exc.value, 409, "event_already_matched", "A leg already belongs to a confirmed transfer."
    )


def test_active_booking_follows_corrections_and_only_categorizing_locks_it(
    session_factory: Factory, db_engine: Engine, books: Books
) -> None:
    ws, cash, card = books.ws, books.chart["cash"], books.chart["card"]
    with transaction(session_factory) as s:
        out, into = _event(s, ws, cash, "-40"), _event(s, ws, card, "40")
        first = _book(s, ws, cash, "-40", out)
        _book(s, ws, card, "40", into)
        category = create_category(
            s, ws, name="Synthetic", parent_id=None, flow_group=FlowGroup.CONSUMPTION
        ).id
    with pytest.raises(AppError) as exc, transaction(session_factory) as s:
        _book(s, ws, cash, "-40", out)
    assert exc.value.code == "source_event_already_booked"

    with _locks(db_engine) as locks, transaction(session_factory) as s:
        moved = categorize_event(s, ws, out, category)
    assert len(locks) == 1
    assert moved is not None and moved.previous_entry_id == first and moved.entry_id != first
    with transaction(session_factory) as s:
        assert _review(s, ws, out).entry_id == moved.entry_id
        match = TransferMatch(
            workspace_id=ws,
            event_a=out,
            event_b=into,
            match_score=Decimal(1),
            status=TransferMatchStatus.PROPOSED,
        )
        s.add(match)
        s.flush()
        match_id = match.id

    with _locks(db_engine) as locks, transaction(session_factory) as s:
        confirmed = confirm_transfer(s, ws, match_id)
        assert s.get_one(JournalEntry, moved.entry_id).status == EntryStatus.REVERSED
        assert _review(s, ws, out).entry_id in confirmed.entry_ids
    assert locks == []


# --------------------------------------------------------------------------- shared queries


def test_shared_queries_at_their_edges(session_factory: Factory, books: Books) -> None:
    ws, cash, security = books.ws, books.chart["cash"], books.chart["security"]
    instrument = books.chart.instrument_id
    with transaction(session_factory) as s:
        # Accounts without counted postings: absent from the many-account form, 0 in the other.
        ids = [cash, books.netted, books.unused]
        assert queries.balances(s, ws, ids) == {cash: 407, books.netted: 0}
        assert queries.balances(s, ws, []) == {}
        assert queries.balance(s, ws, books.unused) == 0
        assert queries.balance(s, ws, cash, through=_day(31)) == 407
        assert queries.balance(s, ws, cash, before=_day(31)) == 400
        assert queries.balance(s, ws, cash, through=_day(31), before=_day(5)) == 1000
        assert not queries.has_history_before(s, ws, cash, _day(2))
        assert queries.has_history_before(s, ws, cash, _day(3))

        # A sold-out position stays listed with quantity 0.
        sale = _move(
            security,
            books.chart["broker_cash"],
            "-50",
            31,
            quantity=Decimal(-1),
            instrument_id=instrument,
        )
        _post(s, ws, sale)
        held = (security, instrument)
        days = [_day(31), _day(1), _day(10), _day(30)]
        assert queries.quantities_by_day(s, ws, [security, cash], days) == {
            _day(1): {},
            _day(10): {held: 4},
            _day(30): {held: 1},
            _day(31): {held: 0},
        }
        assert queries.quantities_by_day(s, ws, [], days[:1]) == {_day(31): {}}
        assert queries.balances_by_day(s, ws, ids, [_day(1), _day(2), _day(15), _day(31)]) == {
            _day(1): {},
            _day(2): {cash: 1000},
            _day(15): {cash: 400, books.netted: 0},
            _day(31): {cash: 407, books.netted: 0},
        }
        assert queries.balances_by_day(s, ws, ids, []) == {}
