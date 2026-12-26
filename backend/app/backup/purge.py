"""Irreversible privacy purge of ALL private data (blueprint section 9).

Deletes, in one database transaction using the coordinated-purge bypass
(``SET LOCAL app.allow_purge = 'on'``):

* every row of every table in the ``private`` schema (workspace, owner account and sessions,
  ledger, imports, portfolio, audit trail, ...), children first;
* every ``ops.job`` row that belonged to a workspace.

After the commit it deletes the private encrypted source blobs, private caches, model artifacts
and (only if explicitly requested) owned backup archives in the configured backup directory.

The public ``research`` and ``market`` schemas and workspace-less jobs are left untouched. The
API owns the confirmation (exact phrase + password re-entry); this module just does the work.
"""

from __future__ import annotations

import contextlib
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import Table, delete, text
from sqlalchemy.orm import Session, sessionmaker

from app.backup.archive import is_archive_name
from app.backup.errors import BackupLocationError
from app.backup.keys import is_within
from app.core.base import PRIVATE, Base
from app.core.config import Settings
from app.core.db import enable_coordinated_purge
from app.jobs.models import Job

CONFIRMATION_PHRASE = "DELETE ALL PRIVATE DATA"

#: What a purge cannot remove. Shown in the UI/API response and documented in the README.
REMNANTS: tuple[str, ...] = (
    "Backup archives outside the configured backup directory, or kept on request, still hold "
    "private data; delete or destroy them separately.",
    "Deleted database rows can persist in PostgreSQL data files and WAL until autovacuum reuses "
    "the space; run VACUUM FULL (or drop the database volume) for stronger removal.",
    "Deleted files are unlinked, not securely overwritten; SSDs, file-system journals and OS "
    "snapshots may retain copies. Full-disk encryption is the recommended mitigation.",
    "The blob and backup key files are kept so you can still restore an existing backup; "
    "destroy them if you no longer need any backup.",
    "Public research and market data (SEC, FRED, FX/price references, the watchlist) are not "
    "private and are kept.",
    "Copies outside this app (downloaded statements, browser caches, exported files) are not "
    "touched.",
)


@dataclass
class PurgeReport:
    rows_deleted: dict[str, int] = field(default_factory=dict)
    jobs_deleted: int = 0
    blobs_deleted: int = 0
    cache_files_deleted: int = 0
    model_files_deleted: int = 0
    backups_deleted: int = 0

    @property
    def total_rows(self) -> int:
        return sum(self.rows_deleted.values())


def private_tables() -> list[Table]:
    """Private tables, children before parents (FK order)."""
    import app.models  # noqa: F401 - registers every table on Base.metadata

    return [t for t in reversed(Base.metadata.sorted_tables) if t.schema == PRIVATE]


def _rowcount(result: object) -> int:
    return int(getattr(result, "rowcount", 0) or 0)


def purge_database(session: Session) -> tuple[dict[str, int], int]:
    """Delete all private rows in the caller's transaction (caller commits)."""
    enable_coordinated_purge(session)
    jobs = _rowcount(session.execute(delete(Job).where(Job.workspace_id.is_not(None))))
    counts: dict[str, int] = {}
    known: set[str] = set()
    for table in private_tables():
        known.add(table.name)
        counts[table.name] = _rowcount(session.execute(table.delete()))
    # Safety net for tables a later migration added without a mapped model.
    names = session.scalars(
        text("SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname = :s ORDER BY 1"),
        {"s": PRIVATE},
    ).all()
    for name in names:
        if name not in known:
            quoted = name.replace('"', '""')
            stmt = f'DELETE FROM {PRIVATE}."{quoted}"'  # noqa: S608 - catalog name, quoted
            result = session.execute(text(stmt))
            counts[name] = _rowcount(result)
    return counts, jobs


def _clear_directory(path: Path) -> int:
    """Delete everything inside ``path`` (the directory itself is kept); returns files removed."""
    if not path.is_dir():
        return 0
    removed = 0
    for child in path.iterdir():
        if child.is_dir() and not child.is_symlink():
            removed += sum(1 for p in child.rglob("*") if p.is_file())
            shutil.rmtree(child)
        else:
            with contextlib.suppress(FileNotFoundError):
                child.unlink()
                removed += 1
    return removed


def _delete_backups(backup_dir: Path) -> int:
    if not backup_dir.is_dir():
        return 0
    removed = 0
    for child in backup_dir.iterdir():
        if child.is_file() and is_archive_name(child.name):
            child.unlink()
            removed += 1
    return removed


def check_purge_locations(settings: Settings) -> None:
    """Refuse a configuration where clearing a private directory would hit other data.

    A private directory may not contain (or be) the public store, the backup directory or a key
    file, nor be a filesystem root or the working directory.
    """
    protected: list[Path] = [settings.public_blob_dir, settings.backup_dir]
    protected += [p for p in (settings.blob_key_file, settings.backup_key_file) if p is not None]
    for directory in (settings.blob_dir, settings.private_cache_dir, settings.model_artifact_dir):
        resolved = directory.resolve()
        if resolved == Path(resolved.anchor) or resolved == Path.cwd().resolve():
            raise BackupLocationError("purge_location_unsafe")
        for other in protected:
            if is_within(other, directory):
                raise BackupLocationError("purge_location_unsafe")


def purge_files(settings: Settings, report: PurgeReport, *, delete_backups: bool) -> None:
    report.blobs_deleted = _clear_directory(settings.blob_dir)
    report.cache_files_deleted = _clear_directory(settings.private_cache_dir)
    report.model_files_deleted = _clear_directory(settings.model_artifact_dir)
    if delete_backups:
        report.backups_deleted = _delete_backups(settings.backup_dir)


def purge_all(
    session_factory: sessionmaker[Session], settings: Settings, *, delete_backups: bool
) -> PurgeReport:
    """Purge the database (one transaction), then private files. Irreversible."""
    check_purge_locations(settings)
    report = PurgeReport()
    with session_factory() as session, session.begin():
        report.rows_deleted, report.jobs_deleted = purge_database(session)
    purge_files(settings, report, delete_backups=delete_backups)
    return report
