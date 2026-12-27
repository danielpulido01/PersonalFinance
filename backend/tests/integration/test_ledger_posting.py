"""Posting service + corrections against a migrated PostgreSQL. Synthetic data only."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from app.core.db import transaction
from app.core.models import AuditEvent, Workspace
from app.ingestion.models import SourceEvent
from app.ledger.accounts import opening_equity_account, suspense_account
from app.ledger.domain import DraftEntry, DraftPosting, LedgerError, ResolvedPosting, SourceLink
from app.ledger.enums import EntryStatus, EntryType
from app.ledger.models import Account, EntrySource, JournalEntry, Posting
from app.ledger.opening_balances import post_opening_balance
from app.ledger.service import (
    _write_posted_entry,
    balance_with_rounding,
    correct_entry,
    post_entry,
    reverse_entry,
)
from tests.support.ledger import PATTERNS
from tests.support.ledger_db import DAY, Chart, build_chart

pytestmark = pytest.mark.integration


@pytest.fixture
def chart(session_factory: sessionmaker[Session], new_workspace: Workspace) -> Chart:
    return build_chart(session_factory, new_workspace.id)


def _usd(chart: Chart, debit: str, credit: str, amount: str = "100.00", **kw: object) -> DraftEntry:
    return DraftEntry(
        effective_date=DAY,
        description="Synthetic entry",
        postings=(
            DraftPosting(chart[debit], Decimal(amount), "USD"),
            DraftPosting(chart[credit], -Decimal(amount), "USD"),
        ),
        **kw,  # type: ignore[arg-type]
    )


def _post(factory: sessionmaker[Session], chart: Chart, draft: DraftEntry) -> uuid.UUID:
    with transaction(factory) as s:
        return post_entry(s, chart.workspace_id, draft).entry.id


def _balances(s: Session, ws: uuid.UUID) -> dict[uuid.UUID, Decimal]:
    rows = s.execute(
        select(Posting.account_id, func.sum(Posting.signed_amount_book))
        .where(Posting.workspace_id == ws)
        .group_by(Posting.account_id)
    )
    return {a: b for a, b in rows}


def _entry_count(s: Session, ws: uuid.UUID) -> int:
    return (
        s.scalar(
            select(func.count()).select_from(JournalEntry).where(JournalEntry.workspace_id == ws)
        )
        or 0
    )


@pytest.mark.parametrize("pattern", PATTERNS, ids=lambda p: p.name)
def test_golden_patterns_post_and_balance(
    session_factory: sessionmaker[Session], chart: Chart, pattern: object
) -> None:
    from tests.support.ledger import Pattern

    assert isinstance(pattern, Pattern)
    extra = (
        {"instrument_id": chart.instrument_id, "quantity": Decimal("3")}
        if pattern.with_instrument
        else {}
    )
    draft = DraftEntry(
        effective_date=DAY,
        type=pattern.entry_type,
        postings=(
            DraftPosting(chart[pattern.debit], Decimal("123.45"), "USD", **extra),  # type: ignore[arg-type]
            DraftPosting(chart[pattern.credit], Decimal("-123.45"), "USD"),
        ),
    )
    entry_id = _post(session_factory, chart, draft)
    with session_factory() as s:
        entry = s.get_one(JournalEntry, entry_id)
        assert entry.status == EntryStatus.POSTED and entry.posted_at is not None
        assert entry.type == pattern.entry_type
        balances = _balances(s, chart.workspace_id)
    assert balances[chart[pattern.debit]] == Decimal("123.45")
    assert balances[chart[pattern.credit]] == Decimal("-123.45")
    assert sum(balances.values()) == 0


def test_cross_currency_entry_records_rate(
    session_factory: sessionmaker[Session], chart: Chart
) -> None:
    draft = DraftEntry(
        effective_date=DAY,
        postings=(
            DraftPosting(chart["expense"], Decimal("51025"), "CRC", fx_rate_id=chart.fx_rate_id),
            DraftPosting(chart["cash_crc"], Decimal("-51025"), "CRC", fx_rate_id=chart.fx_rate_id),
        ),
    )
    entry_id = _post(session_factory, chart, draft)
    with session_factory() as s:
        postings = s.scalars(select(Posting).where(Posting.entry_id == entry_id)).all()
    assert sorted(p.signed_amount_book for p in postings) == [Decimal("-100"), Decimal("100")]
    assert {(p.currency, p.book_currency, p.fx_rate_id) for p in postings} == {
        ("CRC", "USD", chart.fx_rate_id)
    }
    assert all(p.rate_used == Decimal("0.001959823616") for p in postings)


def test_cross_currency_transfer_with_explicit_rounding_line(
    session_factory: sessionmaker[Session], chart: Chart
) -> None:
    draft = DraftEntry(
        effective_date=DAY,
        type=EntryType.TRANSFER,
        postings=(
            DraftPosting(chart["cash"], Decimal("-33.34"), "USD"),
            DraftPosting(chart["cash_crc"], Decimal("17009"), "CRC", fx_rate_id=chart.fx_rate_id),
        ),
    )
    with transaction(session_factory) as s, pytest.raises(LedgerError) as exc:
        post_entry(s, chart.workspace_id, draft)
    assert exc.value.code == "unbalanced_entry"
    with transaction(session_factory) as s:
        balanced = balance_with_rounding(s, chart.workspace_id, draft)
        assert len(balanced.postings) == 3
        entry = post_entry(s, chart.workspace_id, balanced).entry
        rounding = [p for p in entry.postings if p.account_id == balanced.postings[2].account_id]
        assert rounding[0].signed_amount_book == Decimal("0.01")


def test_db_refuses_invalid_post_even_when_validation_is_bypassed(
    session_factory: sessionmaker[Session], chart: Chart
) -> None:
    unbalanced = [
        ResolvedPosting(chart["cash"], Decimal("10"), "USD", Decimal("10"), "USD", Decimal(1)),
        ResolvedPosting(chart["income"], Decimal("-9"), "USD", Decimal("-9"), "USD", Decimal(1)),
    ]
    with pytest.raises(DBAPIError) as exc, transaction(session_factory) as s:
        _write_posted_entry(
            s,
            chart.workspace_id,
            entry_id=uuid.uuid4(),
            effective_date=DAY,
            entry_type="standard",
            description=None,
            policy_version="test",
            postings=unbalanced,
        )
    assert "ledger_entry_balanced" in str(exc.value.orig.diag.constraint_name)  # type: ignore[union-attr]

    # Raw ORM write without the explicit check: the deferred trigger rejects it at COMMIT.
    with pytest.raises(DBAPIError) as exc, transaction(session_factory) as s:
        entry = JournalEntry(
            workspace_id=chart.workspace_id,
            effective_date=DAY,
            type="standard",
            policy_version="test",
        )
        s.add(entry)
        s.flush()
        s.add(
            Posting(
                workspace_id=chart.workspace_id,
                entry_id=entry.id,
                account_id=chart["cash"],
                signed_amount_native=Decimal("5"),
                currency="USD",
                signed_amount_book=Decimal("5"),
                book_currency="USD",
                rate_used=Decimal(1),
            )
        )
        s.flush()
        s.execute(
            update(JournalEntry)
            .where(JournalEntry.id == entry.id)
            .values(status="posted", posted_at=func.now())
        )
    assert "ledger_entry_min_postings" in str(exc.value.orig.diag.constraint_name)  # type: ignore[union-attr]
    with session_factory() as s:
        assert _entry_count(s, chart.workspace_id) == 0


def test_validation_failure_writes_nothing_and_batch_is_atomic(
    session_factory: sessionmaker[Session], chart: Chart
) -> None:
    good = _usd(chart, "cash", "income")
    bad = replace(
        good, postings=(good.postings[0], DraftPosting(chart["income"], Decimal("-1"), "USD"))
    )
    with pytest.raises(LedgerError), transaction(session_factory) as s:
        post_entry(s, chart.workspace_id, good)
        post_entry(s, chart.workspace_id, bad)  # fails -> whole unit of work rolls back
    with session_factory() as s:
        assert _entry_count(s, chart.workspace_id) == 0


def test_post_entry_idempotency_key(session_factory: sessionmaker[Session], chart: Chart) -> None:
    draft = _usd(chart, "cash", "income", idempotency_key="synthetic-import:row-1")
    with transaction(session_factory) as s:
        first = post_entry(s, chart.workspace_id, draft)
    with transaction(session_factory) as s:
        again = post_entry(s, chart.workspace_id, draft)
    assert first.created and not again.created and first.entry.id == again.entry.id
    changed = _usd(chart, "cash", "income", "100.01", idempotency_key="synthetic-import:row-1")
    with pytest.raises(LedgerError) as exc, transaction(session_factory) as s:
        post_entry(s, chart.workspace_id, changed)
    assert exc.value.code == "idempotency_conflict" and exc.value.status_code == 409
    with session_factory() as s:
        assert _entry_count(s, chart.workspace_id) == 1


def test_reversal_is_immutable_and_unique(
    session_factory: sessionmaker[Session], chart: Chart
) -> None:
    entry_id = _post(session_factory, chart, _usd(chart, "expense", "card", "42.00"))
    with transaction(session_factory) as s:
        reversal = reverse_entry(s, chart.workspace_id, entry_id, reason_code="duplicate")
        reversal_id = reversal.id
    with session_factory() as s:
        original = s.get_one(JournalEntry, entry_id)
        rev = s.get_one(JournalEntry, reversal_id)
        assert original.status == EntryStatus.REVERSED
        assert rev.reversal_of == entry_id and rev.type == EntryType.REVERSAL
        assert sorted(p.signed_amount_book for p in rev.postings) == [Decimal("-42"), Decimal("42")]
        assert _balances(s, chart.workspace_id) == {chart["expense"]: 0, chart["card"]: 0}

    # Posted rows can't be edited: not the original, its postings, nor the reversal.
    for stmt in (
        update(JournalEntry).where(JournalEntry.id == entry_id).values(description="edited"),
        update(JournalEntry)
        .where(JournalEntry.id == reversal_id)
        .values(effective_date=date(2026, 1, 1)),
        update(Posting).where(Posting.entry_id == entry_id).values(category_id=None),
        update(Posting).where(Posting.entry_id == reversal_id).values(signed_amount_native=1),
    ):
        with pytest.raises(DBAPIError), transaction(session_factory) as s:
            s.execute(stmt)
    with pytest.raises(DBAPIError), transaction(session_factory) as s:
        s.execute(text("DELETE FROM private.posting WHERE entry_id = :id"), {"id": entry_id})

    for target, code in (
        (entry_id, "entry_already_reversed"),
        (reversal_id, "cannot_reverse_reversal"),
    ):
        with pytest.raises(LedgerError) as exc, transaction(session_factory) as s:
            reverse_entry(s, chart.workspace_id, target)
        assert exc.value.code == code
    # Even bypassing the service, a second reversal row for the same entry is refused (unique).
    with pytest.raises(DBAPIError), transaction(session_factory) as s:
        s.add(
            JournalEntry(
                workspace_id=chart.workspace_id,
                effective_date=DAY,
                type="reversal",
                policy_version="test",
                reversal_of=entry_id,
            )
        )
        s.flush()


def _source_event(factory: sessionmaker[Session], chart: Chart) -> uuid.UUID:
    with transaction(factory) as s:
        event = SourceEvent(
            workspace_id=chart.workspace_id,
            account_id=chart["card"],
            source_namespace="synthetic",
            row_fingerprint=uuid.uuid4().hex,
            booked_date=DAY,
            event_type="purchase",
        )
        s.add(event)
        s.flush()
        return event.id


def test_correction_is_atomic_idempotent_and_moves_source_links(
    session_factory: sessionmaker[Session], chart: Chart
) -> None:
    event_id = _source_event(session_factory, chart)
    original = _usd(chart, "expense", "card", "80.00", sources=(SourceLink(event_id),))
    entry_id = _post(session_factory, chart, original)
    # The event is booked: a second entry can't claim it.
    with pytest.raises(LedgerError) as exc, transaction(session_factory) as s:
        post_entry(
            s, chart.workspace_id, _usd(chart, "expense", "card", sources=(SourceLink(event_id),))
        )
    assert exc.value.code == "source_event_already_booked"

    fixed = _usd(chart, "expense", "card", "8.00")
    with transaction(session_factory) as s:
        result = correct_entry(
            s,
            chart.workspace_id,
            entry_id,
            idempotency_key="corr-key-0001",
            reason_code="wrong_amount",
            replacement=fixed,
        )
        assert result.created and result.replacement is not None
        ids = (result.reversal.id, result.replacement.id)
    with transaction(session_factory) as s:
        replay = correct_entry(
            s,
            chart.workspace_id,
            entry_id,
            idempotency_key="corr-key-0001",
            reason_code="wrong_amount",
            replacement=fixed,
        )
        assert not replay.created and replay.replacement is not None
        assert (replay.reversal.id, replay.replacement.id) == ids
    with pytest.raises(LedgerError) as exc, transaction(session_factory) as s:
        correct_entry(
            s,
            chart.workspace_id,
            entry_id,
            idempotency_key="corr-key-0001",
            reason_code="wrong_amount",
            replacement=_usd(chart, "expense", "card", "9.00"),
        )
    assert exc.value.code == "idempotency_conflict"
    with pytest.raises(LedgerError) as exc, transaction(session_factory) as s:
        correct_entry(
            s,
            chart.workspace_id,
            entry_id,
            idempotency_key="corr-key-0002",
            reason_code="wrong_amount",
            replacement=fixed,
        )
    assert exc.value.code == "entry_already_reversed"

    with session_factory() as s:
        assert _entry_count(s, chart.workspace_id) == 3
        assert _balances(s, chart.workspace_id) == {
            chart["expense"]: Decimal("8"),
            chart["card"]: Decimal("-8"),
        }
        links = s.execute(
            select(EntrySource.entry_id, EntrySource.active).where(
                EntrySource.source_event_id == event_id
            )
        ).all()
        assert set(links) == {(entry_id, False), (ids[1], True)}
        actions = s.scalars(
            select(AuditEvent.action).where(AuditEvent.workspace_id == chart.workspace_id)
        ).all()
        assert "journal_entry.reversed" in actions and "journal_entry.correction_posted" in actions
        # Audit rows carry ids/codes only - never descriptions.
        descriptions = s.scalars(
            select(AuditEvent.reason_code).where(AuditEvent.workspace_id == chart.workspace_id)
        ).all()
        assert all(d is None or "Synthetic" not in d for d in descriptions)


def test_failed_replacement_leaves_original_untouched(
    session_factory: sessionmaker[Session], chart: Chart
) -> None:
    entry_id = _post(session_factory, chart, _usd(chart, "expense", "card"))
    bad = _usd(chart, "expense", "cash_crc")  # USD on a CRC account
    with pytest.raises(LedgerError) as exc, transaction(session_factory) as s:
        correct_entry(
            s,
            chart.workspace_id,
            entry_id,
            idempotency_key="corr-key-bad1",
            reason_code="wrong_account",
            replacement=bad,
        )
    assert exc.value.code == "currency_mismatch"
    with session_factory() as s:
        assert s.get_one(JournalEntry, entry_id).status == EntryStatus.POSTED
        assert _entry_count(s, chart.workspace_id) == 1


def test_opening_balance_uses_equity_and_system_accounts(
    session_factory: sessionmaker[Session], chart: Chart
) -> None:
    with transaction(session_factory) as s:
        card = s.get_one(Account, chart["card"])
        entry = post_opening_balance(
            s, chart.workspace_id, card, balance=Decimal("250.00"), effective_date=DAY
        )
        again = post_opening_balance(
            s, chart.workspace_id, card, balance=Decimal("250.00"), effective_date=DAY
        )
        assert again.id == entry.id
        equity = opening_equity_account(s, chart.workspace_id)
        assert equity.type == "equity" and equity.subtype == "opening_equity"
        amounts = {p.account_id: p.signed_amount_book for p in entry.postings}
        # Liability owed 250 -> credit card, debit opening equity. Not income.
        assert amounts == {card.id: Decimal("-250"), equity.id: Decimal("250")}
        suspense = suspense_account(s, chart.workspace_id, "CRC")
        assert suspense_account(s, chart.workspace_id, "CRC").id == suspense.id
        assert (suspense.subtype, suspense.currency) == ("suspense", "CRC")
