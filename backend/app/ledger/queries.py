"""Read queries on the ledger: lists, which postings count, and which entry books an event.

**Counted postings** are those of ``posted`` and ``reversed`` entries of one workspace: a
reversal is itself a posted entry, so a corrected entry and its reversal both stay in and net
out from the reversal's date on. Drafts never count. ``through`` is inclusive (a closing
balance), ``before`` is exclusive (an opening balance).

**An active booking** is the one active, non-split link from a source event to its entry (a
partial unique index allows one per event).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import ColumnElement, Select, and_, exists, func, or_, select
from sqlalchemy.orm import Session, selectinload

from app.core.days import as_of_each_day, day_index
from app.core.money import DECIMAL_CONTEXT
from app.ledger.enums import AccountStatus, EntrySourceRole, EntryStatus
from app.ledger.models import Account, EntrySource, JournalEntry, Posting

# --------------------------------------------------------------------------- lists


@dataclass(frozen=True)
class ListedEntry:
    """An entry with its postings loaded, and the id of the entry that reverses it."""

    entry: JournalEntry
    reversed_by: uuid.UUID | None


def accounts(
    session: Session, workspace_id: uuid.UUID, *, status: AccountStatus | None = None
) -> Sequence[Account]:
    """The workspace's accounts by type, then label."""
    stmt = select(Account).where(Account.workspace_id == workspace_id)
    if status is not None:
        stmt = stmt.where(Account.status == status)
    return session.scalars(stmt.order_by(Account.type, Account.label)).all()


def journal_entries(
    session: Session,
    workspace_id: uuid.UUID,
    *,
    start: date | None = None,
    end: date | None = None,
    account_id: uuid.UUID | None = None,
    currency: str | None = None,
    after: tuple[date, uuid.UUID] | None = None,
    limit: int,
) -> list[ListedEntry]:
    """Posted and reversed entries, newest first (``effective_date``, then id).

    ``start`` and ``end`` are inclusive. With an account and a currency, one posting must match
    both. ``after`` is the date and id of the last entry already seen.
    """
    stmt = select(JournalEntry).where(
        JournalEntry.workspace_id == workspace_id, JournalEntry.status != EntryStatus.DRAFT
    )
    if start:
        stmt = stmt.where(JournalEntry.effective_date >= start)
    if end:
        stmt = stmt.where(JournalEntry.effective_date <= end)
    if account_id or currency:
        conds = [Posting.entry_id == JournalEntry.id, Posting.workspace_id == workspace_id]
        if account_id:
            conds.append(Posting.account_id == account_id)
        if currency:
            conds.append(Posting.currency == currency)
        stmt = stmt.where(exists().where(and_(*conds)))
    if after:
        day, entry_id = after
        stmt = stmt.where(
            or_(
                JournalEntry.effective_date < day,
                and_(JournalEntry.effective_date == day, JournalEntry.id < entry_id),
            )
        )
    entries = session.scalars(
        stmt.order_by(JournalEntry.effective_date.desc(), JournalEntry.id.desc())
        .limit(limit)
        .options(selectinload(JournalEntry.postings))
    ).all()
    reversals = _reversals(session, workspace_id, [e.id for e in entries])
    return [ListedEntry(e, reversals.get(e.id)) for e in entries]


def _reversals(
    session: Session, workspace_id: uuid.UUID, entry_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, uuid.UUID]:
    """The id of the reversing entry, by the id of the entry it reverses."""
    if not entry_ids:
        return {}
    rows = session.execute(
        select(JournalEntry.reversal_of, JournalEntry.id).where(
            JournalEntry.workspace_id == workspace_id, JournalEntry.reversal_of.in_(entry_ids)
        )
    )
    return {original: reversal for original, reversal in rows if original is not None}


# --------------------------------------------------------------------------- counted postings


def counted_postings(
    workspace_id: uuid.UUID, *, through: date | None = None, before: date | None = None
) -> Select[Posting]:
    """Counted postings joined to their entry. Callers add columns, joins and filters."""
    stmt = (
        select(Posting)
        .select_from(Posting)
        .join(
            JournalEntry,
            and_(
                JournalEntry.workspace_id == Posting.workspace_id,
                JournalEntry.id == Posting.entry_id,
            ),
        )
        .where(
            Posting.workspace_id == workspace_id,
            JournalEntry.status.in_([EntryStatus.POSTED, EntryStatus.REVERSED]),
        )
    )
    if through is not None:
        stmt = stmt.where(JournalEntry.effective_date <= through)
    if before is not None:
        stmt = stmt.where(JournalEntry.effective_date < before)
    return stmt


def balances(
    session: Session,
    workspace_id: uuid.UUID,
    account_ids: Iterable[uuid.UUID],
    *,
    through: date | None = None,
    before: date | None = None,
) -> dict[uuid.UUID, Decimal]:
    """Signed native balance per account; accounts without counted postings are left out."""
    ids = list(account_ids)
    if not ids:
        return {}
    rows = session.execute(
        counted_postings(workspace_id, through=through, before=before)
        .with_only_columns(Posting.account_id, func.sum(Posting.signed_amount_native))
        .where(Posting.account_id.in_(ids))
        .group_by(Posting.account_id)
    )
    return {account_id: Decimal(total) for account_id, total in rows}


def balance(
    session: Session,
    workspace_id: uuid.UUID,
    account_id: uuid.UUID,
    *,
    through: date | None = None,
    before: date | None = None,
) -> Decimal:
    """Signed native balance of one account; 0 without counted postings."""
    found = balances(session, workspace_id, [account_id], through=through, before=before)
    return found.get(account_id) or Decimal(0)


def balances_by_day(
    session: Session,
    workspace_id: uuid.UUID,
    account_ids: Iterable[uuid.UUID],
    days: Iterable[date],
) -> dict[date, dict[uuid.UUID, Decimal]]:
    """:func:`balances` through each of ``days``, read with one query."""
    ids, ordered = list(account_ids), sorted(set(days))
    if not ids or not ordered:
        return {day: {} for day in ordered}
    index = day_index(JournalEntry.effective_date, ordered).label("day_index")
    rows = session.execute(
        counted_postings(workspace_id, through=ordered[-1])
        .with_only_columns(index, Posting.account_id, func.sum(Posting.signed_amount_native))
        .where(Posting.account_id.in_(ids))
        .group_by(index, Posting.account_id)
    )
    return as_of_each_day(ordered, ((n, a, Decimal(t)) for n, a, t in rows), DECIMAL_CONTEXT.add)


def quantities_by_day(
    session: Session,
    workspace_id: uuid.UUID,
    account_ids: Iterable[uuid.UUID],
    days: Iterable[date],
) -> dict[date, dict[tuple[uuid.UUID, uuid.UUID], Decimal]]:
    """Signed quantity per (account, instrument) through each of ``days``, with one query.

    Only pairs with counted instrument postings up to that day; a sold-out position stays, at 0.
    """
    ids, ordered = list(account_ids), sorted(set(days))
    if not ids or not ordered:
        return {day: {} for day in ordered}
    index = day_index(JournalEntry.effective_date, ordered).label("day_index")
    rows = session.execute(
        counted_postings(workspace_id, through=ordered[-1])
        .with_only_columns(
            index, Posting.account_id, Posting.instrument_id, func.sum(Posting.signed_quantity)
        )
        .where(Posting.account_id.in_(ids), Posting.instrument_id.is_not(None))
        .group_by(index, Posting.account_id, Posting.instrument_id)
    )
    movements = ((n, (a, i), Decimal(q)) for n, a, i, q in rows if i is not None and q is not None)
    return as_of_each_day(ordered, movements, DECIMAL_CONTEXT.add)


def has_history_before(
    session: Session, workspace_id: uuid.UUID, account_id: uuid.UUID, day: date
) -> bool:
    """Whether the account has any counted posting dated before ``day``."""
    found = session.scalar(
        counted_postings(workspace_id, before=day)
        .with_only_columns(Posting.id)
        .where(Posting.account_id == account_id)
        .limit(1)
    )
    return found is not None


# --------------------------------------------------------------------------- active bookings


def is_active_booking(workspace_id: uuid.UUID) -> ColumnElement[bool]:
    """Condition on ``EntrySource``: the link that books its event (split links do not)."""
    return and_(
        EntrySource.workspace_id == workspace_id,
        EntrySource.active.is_(True),
        EntrySource.role != EntrySourceRole.SPLIT,
    )


def active_booking(
    session: Session, workspace_id: uuid.UUID, event_id: uuid.UUID, *, lock: bool = False
) -> EntrySource | None:
    """The active link of an event. ``lock`` holds its row until the transaction ends, so a
    concurrent correction waits; the caller then checks the entry's status itself."""
    stmt = select(EntrySource).where(
        is_active_booking(workspace_id), EntrySource.source_event_id == event_id
    )
    if lock:
        stmt = stmt.with_for_update()
    return session.scalars(stmt).one_or_none()


def active_entry(
    session: Session, workspace_id: uuid.UUID, event_id: uuid.UUID
) -> JournalEntry | None:
    """The posted (not reversed) entry that books an event. Takes no lock."""
    return session.scalars(
        select(JournalEntry)
        .join(
            EntrySource,
            and_(
                EntrySource.workspace_id == JournalEntry.workspace_id,
                EntrySource.entry_id == JournalEntry.id,
            ),
        )
        .where(
            is_active_booking(workspace_id),
            EntrySource.source_event_id == event_id,
            JournalEntry.status == EntryStatus.POSTED,
        )
    ).one_or_none()
