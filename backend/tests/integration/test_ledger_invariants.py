"""DB-level ledger invariants (PL/pgSQL triggers + constraints). Synthetic amounts only."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.core.db import enable_coordinated_purge, transaction
from app.core.models import Workspace
from app.ledger.enums import AccountType, EntryStatus
from app.ledger.models import Account, JournalEntry, Posting

pytestmark = pytest.mark.integration

POLICY = "test-policy-1"


@dataclass(frozen=True)
class Books:
    workspace_id: uuid.UUID
    cash_usd: uuid.UUID
    cash_crc: uuid.UUID
    income: uuid.UUID


@pytest.fixture
def books(session_factory: sessionmaker[Session], new_workspace: Workspace) -> Books:
    ws = new_workspace.id
    with transaction(session_factory) as s:
        cash_usd = Account(
            workspace_id=ws,
            label="Synthetic checking USD",
            type=AccountType.ASSET,
            subtype="checking",
            currency="USD",
        )
        cash_crc = Account(
            workspace_id=ws,
            label="Synthetic checking CRC",
            type=AccountType.ASSET,
            subtype="checking",
            currency="CRC",
        )
        income = Account(
            workspace_id=ws, label="Synthetic salary", type=AccountType.INCOME, subtype="salary"
        )
        s.add_all([cash_usd, cash_crc, income])
        s.flush()
        return Books(ws, cash_usd.id, cash_crc.id, income.id)


def _posting(
    b: Books, entry_id: uuid.UUID, account: uuid.UUID, amount: str, **kw: object
) -> Posting:
    values: dict[str, object] = {
        "workspace_id": b.workspace_id,
        "entry_id": entry_id,
        "account_id": account,
        "signed_amount_native": Decimal(amount),
        "currency": "USD",
        "signed_amount_book": Decimal(amount),
        "book_currency": "USD",
        "rate_used": Decimal(1),
    }
    values.update(kw)
    return Posting(**values)


def _draft(s: Session, b: Books, *, description: str = "Synthetic salary") -> JournalEntry:
    entry = JournalEntry(
        workspace_id=b.workspace_id,
        effective_date=date(2026, 1, 15),
        type="income",
        description=description,
        policy_version=POLICY,
    )
    s.add(entry)
    s.flush()
    return entry


def _post(s: Session, entry: JournalEntry) -> None:
    entry.status = EntryStatus.POSTED
    entry.posted_at = datetime(2026, 1, 15, tzinfo=UTC)
    s.flush()


def _constraint(exc: DBAPIError) -> str | None:
    diag = getattr(exc.orig, "diag", None)
    return getattr(diag, "constraint_name", None)


def _posted_entry(factory: sessionmaker[Session], b: Books) -> uuid.UUID:
    with transaction(factory) as s:
        entry = _draft(s, b)
        s.add_all(
            [
                _posting(b, entry.id, b.cash_usd, "100.00"),
                _posting(b, entry.id, b.income, "-100.00"),
            ]
        )
        s.flush()
        _post(s, entry)
        return entry.id


def test_balanced_posted_entry_commits_with_exact_decimals(
    session_factory: sessionmaker[Session], books: Books
) -> None:
    entry_id = _posted_entry(session_factory, books)
    with session_factory() as s:
        amounts = s.scalars(
            select(Posting.signed_amount_native).where(Posting.entry_id == entry_id)
        ).all()
    assert sorted(amounts) == [Decimal("-100.00000000"), Decimal("100.00000000")]
    assert all(isinstance(a, Decimal) for a in amounts)


def test_cross_currency_entry_balances_in_book_currency(
    session_factory: sessionmaker[Session], books: Books
) -> None:
    with transaction(session_factory) as s:
        entry = _draft(s, books)
        s.add_all(
            [
                _posting(
                    books,
                    entry.id,
                    books.cash_crc,
                    "51234.5",
                    currency="CRC",
                    signed_amount_book=Decimal("100.00"),
                    rate_used=Decimal("0.001951810"),
                ),
                _posting(books, entry.id, books.income, "-100.00"),
            ]
        )
        s.flush()
        _post(s, entry)


def test_unbalanced_posted_entry_rejected_at_commit(
    session_factory: sessionmaker[Session], books: Books
) -> None:
    s = session_factory()
    try:
        s.begin()
        entry = _draft(s, books)
        s.add_all(
            [
                _posting(books, entry.id, books.cash_usd, "100.00"),
                _posting(books, entry.id, books.income, "-99.99"),
            ]
        )
        s.flush()
        _post(s, entry)  # deferred: nothing fails before COMMIT
        with pytest.raises(IntegrityError) as excinfo:
            s.commit()
        assert _constraint(excinfo.value) == "ledger_entry_balanced"
    finally:
        s.close()


def test_unbalanced_draft_is_allowed(session_factory: sessionmaker[Session], books: Books) -> None:
    with transaction(session_factory) as s:
        entry = _draft(s, books)
        s.add(_posting(books, entry.id, books.cash_usd, "100.00"))


@pytest.mark.parametrize("posting_count", [0, 1])
def test_posted_entry_needs_two_postings(
    session_factory: sessionmaker[Session], books: Books, posting_count: int
) -> None:
    s = session_factory()
    try:
        s.begin()
        entry = _draft(s, books)
        if posting_count:
            s.add(_posting(books, entry.id, books.cash_usd, "100.00"))
            s.flush()
        _post(s, entry)
        with pytest.raises(IntegrityError) as excinfo:
            s.commit()
        assert _constraint(excinfo.value) == "ledger_entry_min_postings"
    finally:
        s.close()


def test_posting_book_currency_must_match_workspace(
    session_factory: sessionmaker[Session], books: Books
) -> None:
    with pytest.raises(IntegrityError) as excinfo, transaction(session_factory) as s:
        entry = _draft(s, books)
        s.add(
            _posting(books, entry.id, books.income, "100.00", currency="CRC", book_currency="CRC")
        )
        s.flush()
    assert _constraint(excinfo.value) == "ledger_entry_book_currency"


def test_posting_currency_must_match_account_denomination(
    session_factory: sessionmaker[Session], books: Books
) -> None:
    with pytest.raises(IntegrityError) as excinfo, transaction(session_factory) as s:
        entry = _draft(s, books)
        s.add(
            _posting(
                books,
                entry.id,
                books.cash_usd,
                "100.00",
                currency="CRC",
                signed_amount_book=Decimal("0.20"),
                rate_used=Decimal("0.002"),
            )
        )
        s.flush()
    assert _constraint(excinfo.value) == "ledger_posting_account_currency"


@pytest.mark.parametrize(
    ("overrides", "constraint"),
    [
        (
            {"signed_amount_native": Decimal(0), "signed_amount_book": Decimal(0)},
            {"ck_posting_native_nonzero", "ck_posting_book_nonzero"},
        ),
        (
            {"rate_used": Decimal(0)},
            {"ck_posting_rate_positive", "ck_posting_same_currency_identity"},
        ),
        ({"rate_used": Decimal("1.5")}, {"ck_posting_same_currency_identity"}),
        (
            {"signed_amount_book": Decimal("-100.00")},
            {"ck_posting_same_sign", "ck_posting_same_currency_identity"},
        ),
    ],
)
def test_posting_check_constraints(
    session_factory: sessionmaker[Session],
    books: Books,
    overrides: dict[str, object],
    constraint: set[str],
) -> None:
    with pytest.raises(IntegrityError) as excinfo, transaction(session_factory) as s:
        entry = _draft(s, books)
        s.add(_posting(books, entry.id, books.cash_usd, "100.00", **overrides))
        s.flush()
    # PostgreSQL reports whichever violated CHECK it evaluates first.
    assert _constraint(excinfo.value) in constraint


def test_posted_entry_update_and_delete_rejected(
    session_factory: sessionmaker[Session], books: Books
) -> None:
    entry_id = _posted_entry(session_factory, books)
    for stmt in (
        update(JournalEntry).where(JournalEntry.id == entry_id).values(description="edited"),
        update(JournalEntry)
        .where(JournalEntry.id == entry_id)
        .values(status="draft", posted_at=None),
        delete(JournalEntry).where(JournalEntry.id == entry_id),
    ):
        with pytest.raises(IntegrityError) as excinfo, transaction(session_factory) as s:
            s.execute(stmt)
        assert _constraint(excinfo.value) == "ledger_posted_immutable"


def test_posted_postings_update_delete_insert_rejected(
    session_factory: sessionmaker[Session], books: Books
) -> None:
    entry_id = _posted_entry(session_factory, books)
    for stmt in (
        update(Posting)
        .where(Posting.entry_id == entry_id)
        .values(
            signed_amount_native=Posting.signed_amount_native * 2,
            signed_amount_book=Posting.signed_amount_book * 2,
        ),
        delete(Posting).where(Posting.entry_id == entry_id),
    ):
        with pytest.raises(IntegrityError) as excinfo, transaction(session_factory) as s:
            s.execute(stmt)
        assert _constraint(excinfo.value) == "ledger_posted_immutable"

    with pytest.raises(IntegrityError) as excinfo, transaction(session_factory) as s:
        s.add(_posting(books, entry_id, books.cash_usd, "1.00"))
        s.flush()
    assert _constraint(excinfo.value) == "ledger_posted_immutable"


def test_reversal_marks_original_status_only(
    session_factory: sessionmaker[Session], books: Books
) -> None:
    original = _posted_entry(session_factory, books)
    with transaction(session_factory) as s:
        reversal = _draft(s, books, description="Synthetic reversal")
        reversal.reversal_of = original
        reversal.type = "reversal"
        s.add_all(
            [
                _posting(books, reversal.id, books.cash_usd, "-100.00"),
                _posting(books, reversal.id, books.income, "100.00"),
            ]
        )
        s.flush()
        _post(s, reversal)
        s.execute(update(JournalEntry).where(JournalEntry.id == original).values(status="reversed"))
    # Changing anything else along with the status is still rejected.
    with pytest.raises(IntegrityError), transaction(session_factory) as s:
        s.execute(
            update(JournalEntry)
            .where(JournalEntry.id == reversal.id)
            .values(status="reversed", description="sneaky edit")
        )
    # A second reversal of the same entry violates the unique reversal link.
    with pytest.raises(IntegrityError) as excinfo, transaction(session_factory) as s:
        dup = _draft(s, books)
        dup.reversal_of = original
        s.flush()
    assert _constraint(excinfo.value) == "uq_journal_entry_reversal_of"


def test_draft_cannot_be_reversed(session_factory: sessionmaker[Session], books: Books) -> None:
    with pytest.raises(IntegrityError) as excinfo, transaction(session_factory) as s:
        entry = _draft(s, books)
        entry.status = EntryStatus.REVERSED
        entry.posted_at = datetime(2026, 1, 15, tzinfo=UTC)
        s.flush()
    assert _constraint(excinfo.value) == "ledger_entry_status_transition"


def test_drafts_are_editable_and_deletable(
    session_factory: sessionmaker[Session], books: Books
) -> None:
    with transaction(session_factory) as s:
        entry = _draft(s, books)
        p = _posting(books, entry.id, books.cash_usd, "5.00")
        s.add(p)
        s.flush()
        p.signed_amount_native = p.signed_amount_book = Decimal("6.00")
        s.flush()
        s.delete(p)
        s.flush()
        s.delete(entry)


def test_coordinated_purge_bypass_is_transaction_local(
    session_factory: sessionmaker[Session], books: Books
) -> None:
    entry_id = _posted_entry(session_factory, books)
    with transaction(session_factory) as s:
        enable_coordinated_purge(s)
        s.execute(delete(Posting).where(Posting.entry_id == entry_id))
        s.execute(delete(JournalEntry).where(JournalEntry.id == entry_id))
    with session_factory() as s:
        assert s.get(JournalEntry, entry_id) is None
        flag = s.execute(text("SELECT current_setting('app.allow_purge', true)")).scalar()
        assert flag in (None, "")

    # The bypass does not leak into later transactions.
    other = _posted_entry(session_factory, books)
    with pytest.raises(IntegrityError), transaction(session_factory) as s:
        s.execute(delete(JournalEntry).where(JournalEntry.id == other))


def test_purge_still_requires_removing_whole_entries(
    session_factory: sessionmaker[Session], books: Books
) -> None:
    entry_id = _posted_entry(session_factory, books)
    s = session_factory()
    try:
        s.begin()
        enable_coordinated_purge(s)
        s.execute(
            delete(Posting).where(Posting.entry_id == entry_id, Posting.account_id == books.income)
        )
        with pytest.raises(IntegrityError) as excinfo:
            s.commit()
        assert _constraint(excinfo.value) == "ledger_entry_min_postings"
    finally:
        s.close()


def test_restrictive_delete_of_account_with_postings(
    session_factory: sessionmaker[Session], books: Books
) -> None:
    _posted_entry(session_factory, books)
    with pytest.raises(IntegrityError), transaction(session_factory) as s:
        s.execute(delete(Account).where(Account.id == books.cash_usd))
    with pytest.raises(IntegrityError), transaction(session_factory) as s:
        enable_coordinated_purge(s)  # purge does not cascade: children must go first
        s.execute(delete(Workspace).where(Workspace.id == books.workspace_id))
