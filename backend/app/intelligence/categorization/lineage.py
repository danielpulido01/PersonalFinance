"""Where a booked event came from: file, staged row, entries and feedback."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from app.core.scoped import find_scoped
from app.ingestion.models import ImportBatch, SourceEvent, SourceFile, StagedRow
from app.intelligence.categorization.categorizing import _load_event
from app.intelligence.models import CategoryFeedback
from app.ledger.models import Account, EntrySource, JournalEntry


@dataclass(frozen=True)
class LineageEntry:
    entry: JournalEntry
    active: bool


@dataclass(frozen=True)
class Lineage:
    event: SourceEvent
    account: Account
    batch: ImportBatch | None
    source_file: SourceFile | None
    staged_row: StagedRow | None
    entries: list[LineageEntry]
    feedback: list[CategoryFeedback]


def lineage(session: Session, workspace_id: uuid.UUID, event_id: uuid.UUID) -> Lineage:
    """Where a transaction came from: import batch, staged row, entries and feedback history."""
    event = _load_event(session, workspace_id, event_id)
    account = session.get(Account, event.account_id)
    assert account is not None  # noqa: S101 - FK
    batch = session.get(ImportBatch, event.import_batch_id) if event.import_batch_id else None
    source_file = session.get(SourceFile, batch.file_id) if batch else None
    staged = None
    staged_id = event.canonical_payload.get("staged_row_id")
    if staged_id:
        try:
            staged = find_scoped(session, StagedRow, uuid.UUID(str(staged_id)), workspace_id)
        except ValueError:
            staged = None
    links = list(
        session.execute(
            select(JournalEntry, EntrySource.active)
            .join(
                EntrySource,
                and_(
                    EntrySource.entry_id == JournalEntry.id,
                    EntrySource.workspace_id == workspace_id,
                ),
            )
            .where(EntrySource.source_event_id == event.id)
            .order_by(JournalEntry.created_at, JournalEntry.id)
        )
    )
    original_ids = [e.id for e, _ in links]
    reversals = (
        list(
            session.scalars(
                select(JournalEntry).where(
                    JournalEntry.workspace_id == workspace_id,
                    JournalEntry.reversal_of.in_(original_ids),
                )
            )
        )
        if original_ids
        else []
    )
    entries = [LineageEntry(e, bool(active)) for e, active in links]
    entries += [LineageEntry(r, False) for r in reversals]
    entries.sort(key=lambda le: (le.entry.created_at, le.entry.posted_at or le.entry.created_at))
    feedback = list(
        session.scalars(
            select(CategoryFeedback)
            .where(
                CategoryFeedback.workspace_id == workspace_id,
                CategoryFeedback.event_id == event.id,
            )
            .order_by(CategoryFeedback.reviewed_at, CategoryFeedback.created_at)
        )
    )
    return Lineage(event, account, batch, source_file, staged, entries, feedback)
