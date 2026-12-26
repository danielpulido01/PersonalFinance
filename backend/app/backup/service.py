"""Backup/restore entry points wired to :class:`~app.core.config.Settings` (API, job, CLI)."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.backup.archive import (
    BackupResult,
    RestoreResult,
    create_backup,
    known_revisions,
    restore_backup,
)
from app.backup.errors import BackupError
from app.backup.keys import check_backup_dir, key_fingerprint, load_backup_key
from app.core.config import Settings
from app.core.storage import StorageError, load_blob_key
from app.jobs.models import Job
from app.jobs.registry import JobContext, PermanentJobError

BACKUP_JOB_TYPE = "settings.backup"


def blob_key_fingerprint(settings: Settings) -> str | None:
    try:
        return key_fingerprint(load_blob_key(settings))
    except StorageError:
        return None


def run_configured_backup(
    settings: Settings,
    *,
    output_dir: Path | None = None,
    key_file: Path | None = None,
    database_url: str | None = None,
) -> BackupResult:
    key = load_backup_key(settings, key_file)
    target = check_backup_dir(settings, output_dir)
    return create_backup(
        database_url=database_url or settings.database_url.get_secret_value(),
        backup_key=key,
        blob_dir=settings.blob_dir,
        output_dir=target,
        pg_prefix=settings.backup_pg_exec,
        blob_key_fingerprint=blob_key_fingerprint(settings),
    )


def run_configured_restore(
    settings: Settings,
    archive: Path,
    *,
    key_file: Path | None = None,
    database_url: str | None = None,
    blob_dir: Path | None = None,
) -> RestoreResult:
    key = load_backup_key(settings, key_file)
    return restore_backup(
        archive=archive,
        backup_key=key,
        database_url=database_url or settings.database_url.get_secret_value(),
        blob_dir=blob_dir or settings.blob_dir,
        pg_prefix=settings.backup_pg_exec,
        revisions=known_revisions(),
        blob_key_fingerprint=blob_key_fingerprint(settings),
    )


def backup_job(session: Session, ctx: JobContext) -> None:
    """Job handler: write one encrypted backup; the archive file name becomes the resource id."""
    try:
        result = run_configured_backup(ctx.settings)
    except BackupError as exc:
        raise PermanentJobError(exc.code) from None
    session.execute(update(Job).where(Job.id == ctx.job_id).values(resource_id=result.path.name))
