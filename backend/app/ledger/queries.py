"""Shared read queries on the ledger: which postings count, and which entry books an event.

**Counted postings** are those of ``posted`` and ``reversed`` entries of one workspace: a
reversal is itself a posted entry, so a corrected entry and its reversal both stay in and net
out from the reversal's date on. Drafts never count. ``through`` is inclusive (a closing
balance), ``before`` is exclusive (an opening balance).

**An active booking** is the one active, non-split link from a source event to its entry (a
partial unique index allows one per event).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from datetime import date
from decimal import Decimal

from sqlalchemy import ColumnElement, Select, and_, func, select
from sqlalchemy.orm import Session

from app.ledger.enums import EntrySourceRole, EntryStatus
from app.ledger.models import EntrySource, JournalEntry, Posting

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


def quantities(
    session: Session,
    workspace_id: uuid.UUID,
    account_ids: Iterable[uuid.UUID],
    *,
    through: date | None = None,
) -> dict[tuple[uuid.UUID, uuid.UUID], Decimal]:
    """Signed quantity per (account, instrument) with counted instrument postings."""
    ids = list(account_ids)
    if not ids:
        return {}
    rows = session.execute(
        counted_postings(workspace_id, through=through)
        .with_only_columns(
            Posting.account_id, Posting.instrument_id, func.sum(Posting.signed_quantity)
        )
        .where(Posting.account_id.in_(ids), Posting.instrument_id.is_not(None))
        .group_by(Posting.account_id, Posting.instrument_id)
    )
    return {(a, i): Decimal(q) for a, i, q in rows if i is not None and q is not None}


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
