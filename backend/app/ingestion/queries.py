"""Read queries on imports: the history list, staged rows, duplicates and stored raw files."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.ingestion.enums import StagedRowStatus
from app.ingestion.models import ImportBatch, SourceEvent, SourceFile, StagedRow
from app.ingestion.raw_retention import RAW_EXPIRED_REF
from app.ingestion.staging import parse_jobs_for
from app.jobs.models import Job


@dataclass(frozen=True)
class ListedImport:
    batch: ImportBatch
    job: Job | None


@dataclass(frozen=True)
class Duplicate:
    """A staged row that matches an event already imported, or may do so."""

    row_number: int
    status: StagedRowStatus
    reason: str
    matched_source_event_id: uuid.UUID | None


@dataclass(frozen=True)
class RawFiles:
    """How many uploaded files still have their raw content."""

    kept: int
    expired: int
    next_expiry: date | None


def imports(
    session: Session, workspace_id: uuid.UUID, *, account_id: uuid.UUID | None = None, limit: int
) -> list[ListedImport]:
    """The workspace's imports with their parse jobs, newest first."""
    stmt = select(ImportBatch).where(ImportBatch.workspace_id == workspace_id)
    if account_id is not None:
        stmt = stmt.where(ImportBatch.account_id == account_id)
    batches = session.scalars(
        stmt.order_by(ImportBatch.created_at.desc(), ImportBatch.id.desc()).limit(limit)
    ).all()
    jobs = parse_jobs_for(session, batches)
    return [ListedImport(b, jobs.get(b.id)) for b in batches]


def import_of_sync(session: Session, job: Job) -> ImportBatch | None:
    """The import a sync job staged, or ``None`` until its statement was fetched."""
    return session.scalars(
        select(ImportBatch)
        .where(
            ImportBatch.workspace_id == job.workspace_id,
            ImportBatch.counters["sync"]["job_id"].astext == str(job.id),
        )
        .limit(1)
    ).first()


def staged_rows(
    session: Session,
    batch: ImportBatch,
    *,
    status: StagedRowStatus | None = None,
    after_row: int | None = None,
    limit: int,
) -> Sequence[StagedRow]:
    """The import's rows in file order, from the one after ``after_row``."""
    stmt = select(StagedRow).where(
        StagedRow.workspace_id == batch.workspace_id, StagedRow.batch_id == batch.id
    )
    if status is not None:
        stmt = stmt.where(StagedRow.status == status)
    if after_row is not None:
        stmt = stmt.where(StagedRow.row_number > after_row)
    return session.scalars(stmt.order_by(StagedRow.row_number).limit(limit)).all()


def duplicates(session: Session, batch: ImportBatch, *, limit: int) -> list[Duplicate]:
    """The import's duplicates and duplicate candidates, in file order."""
    rows = session.scalars(
        select(StagedRow)
        .where(
            StagedRow.workspace_id == batch.workspace_id,
            StagedRow.batch_id == batch.id,
            func.jsonb_typeof(StagedRow.normalized["duplicate"]) == "object",
        )
        .order_by(StagedRow.row_number)
        .limit(limit)
    )
    return [
        Duplicate(
            row_number=r.row_number,
            status=StagedRowStatus(r.status),
            reason=r.normalized["duplicate"]["reason"],
            matched_source_event_id=matched_event_id(r),
        )
        for r in rows
        if r.normalized["duplicate"]
    ]


def matched_event_id(row: StagedRow) -> uuid.UUID | None:
    """The existing event this row was matched with as a duplicate (candidate)."""
    duplicate = row.normalized.get("duplicate")
    matched = duplicate.get("matched_source_event_id") if duplicate else None
    return uuid.UUID(matched) if matched else None


def matched_events(
    session: Session, workspace_id: uuid.UUID, rows: Sequence[StagedRow]
) -> dict[uuid.UUID, SourceEvent]:
    """The events these rows were matched with, by id, in one query."""
    ids = {event_id for r in rows if (event_id := matched_event_id(r))}
    if not ids:
        return {}
    events = session.scalars(
        select(SourceEvent).where(SourceEvent.workspace_id == workspace_id, SourceEvent.id.in_(ids))
    )
    return {e.id: e for e in events}


def raw_files(session: Session, workspace_id: uuid.UUID) -> RawFiles:
    is_expired = SourceFile.encrypted_blob_ref == RAW_EXPIRED_REF
    kept, expired, next_expiry = session.execute(
        select(
            func.count().filter(~is_expired),
            func.count().filter(is_expired),
            func.min(SourceFile.retention_until).filter(~is_expired),
        ).where(SourceFile.workspace_id == workspace_id)
    ).one()
    return RawFiles(kept=kept, expired=expired, next_expiry=next_expiry)
