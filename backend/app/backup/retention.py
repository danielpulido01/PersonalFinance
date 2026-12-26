"""Raw-source retention: delete expired encrypted source blobs, keep hashes and normalized data.

Each ``private.source_file`` gets ``retention_until = import date + raw_retention_days`` (default
90; 0 keeps raw sources forever). Rows without a stored date (older imports) fall back to
``imported_at + raw_retention_days``. The retention job deletes the blob of every expired file
and replaces ``encrypted_blob_ref`` with the tombstone :data:`RAW_EXPIRED_REF`; the row (content
hash, size, parser version), staged rows, source events and ledger entries are all kept, plus a
``source_file.raw_expired`` audit event.

Files whose import is still waiting to be parsed (batch ``uploaded``) are skipped. Deleting raw
sources reduces future auditability: the original statement can no longer be re-parsed or shown
(:data:`AUDITABILITY_WARNING`). Re-uploading the same bytes stores the blob again.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from sqlalchemy import Date, cast, exists, func, literal, select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.models import AuditEvent
from app.ingestion.enums import ImportStage
from app.ingestion.models import ImportBatch, SourceFile
from app.jobs.models import Job
from app.jobs.queue import enqueue
from app.jobs.registry import JobContext, PermanentJobError

RETENTION_JOB_TYPE = "retention.raw_sources"
RAW_EXPIRED_REF = "expired"
AUDITABILITY_WARNING = (
    "Deleting raw source files reduces future auditability: expired statements can no longer "
    "be re-parsed or inspected. Content hashes, normalized transactions and ledger entries are "
    "kept."
)
_BLOB_ID = re.compile(r"^[0-9a-f]{32}$")


@dataclass(frozen=True)
class RetentionResult:
    expired: int
    blobs_deleted: int
    skipped_pending: int


def retention_until_for(settings: Settings, imported_on: date) -> date | None:
    """The retention date for a file imported on ``imported_on`` (None = keep forever)."""
    if settings.raw_retention_days == 0:
        return None
    return imported_on + timedelta(days=settings.raw_retention_days)


def _delete_blob_file(blob_dir: Path, blob_id: str) -> bool:
    if not _BLOB_ID.fullmatch(blob_id):
        return False
    try:
        (blob_dir / blob_id[:2] / blob_id).unlink()
    except FileNotFoundError:
        return False
    return True


def expire_raw_sources(
    session: Session,
    workspace_id: uuid.UUID,
    *,
    blob_dir: Path,
    retention_days: int,
    today: date,
    actor: str = "system",
) -> RetentionResult:
    """Expire raw blobs past their retention date (caller's transaction; flushes)."""
    fallback = (
        cast(SourceFile.imported_at, Date) + literal(retention_days) if retention_days > 0 else None
    )
    effective = (
        func.coalesce(SourceFile.retention_until, fallback)
        if fallback is not None
        else SourceFile.retention_until
    )
    pending = exists().where(
        ImportBatch.workspace_id == SourceFile.workspace_id,
        ImportBatch.file_id == SourceFile.id,
        ImportBatch.status == ImportStage.UPLOADED,
    )
    base = select(SourceFile).where(
        SourceFile.workspace_id == workspace_id,
        SourceFile.encrypted_blob_ref != RAW_EXPIRED_REF,
        effective < today,
    )
    skipped = session.scalar(select(func.count()).select_from(base.where(pending).subquery()))
    rows = session.scalars(
        base.where(~pending).order_by(SourceFile.id).with_for_update(skip_locked=True)
    ).all()
    deleted = 0
    for row in rows:
        blob_id = row.encrypted_blob_ref
        row.encrypted_blob_ref = RAW_EXPIRED_REF
        session.add(
            AuditEvent(
                workspace_id=workspace_id,
                action="source_file.raw_expired",
                entity_type="source_file",
                entity_id=row.id,
                actor=actor,
                reason_code="retention",
            )
        )
        session.flush()
        if _delete_blob_file(blob_dir, blob_id):
            deleted += 1
    return RetentionResult(expired=len(rows), blobs_deleted=deleted, skipped_pending=skipped or 0)


def retention_job(session: Session, ctx: JobContext) -> None:
    """Job handler: expire raw sources of the job's workspace (idempotent)."""
    if ctx.workspace_id is None:
        raise PermanentJobError("workspace_required")
    expire_raw_sources(
        session,
        ctx.workspace_id,
        blob_dir=ctx.settings.blob_dir,
        retention_days=ctx.settings.raw_retention_days,
        today=datetime.now(UTC).date(),
    )


def enqueue_retention(session: Session, workspace_id: uuid.UUID, today: date) -> Job:
    """Enqueue today's retention run for the workspace (one per workspace per day)."""
    job, _ = enqueue(
        session,
        job_type=RETENTION_JOB_TYPE,
        idempotency_key=f"{RETENTION_JOB_TYPE}:{workspace_id}:{today.isoformat()}",
        workspace_id=workspace_id,
    )
    return job
