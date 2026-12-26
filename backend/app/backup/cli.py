"""Backup/restore command line (cross-platform; used by ``scripts/backup.py`` / ``restore.py``).

Run from ``backend/`` (settings come from ``WI_*`` env vars / ``.env``)::

    python -m uv run python -m app.backup.cli generate-key <path>
    python -m uv run python -m app.backup.cli backup [--output-dir DIR] [--key-file F]
        [--pg-exec "docker compose exec -T postgres"] [--database-url URL]
    python -m uv run python -m app.backup.cli verify ARCHIVE [--key-file F]
    python -m uv run python -m app.backup.cli restore ARCHIVE --database-url URL_OF_EMPTY_DB
        [--blob-dir DIR] [--key-file F] [--pg-exec ...]

Exit codes: 0 ok, 2 refused/failed (a fixed error code is printed; never paths or data).
"""

from __future__ import annotations

import argparse
import shlex
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO

from app.backup.archive import verify_backup
from app.backup.errors import BackupError
from app.backup.keys import load_backup_key
from app.backup.service import run_configured_backup, run_configured_restore
from app.core.config import Settings
from app.core.storage import write_key_file


def _say(message: str, file: TextIO | None = None) -> None:
    (file or sys.stdout).write(message + "\n")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="wi-backup", description="Encrypted backup/restore")
    sub = parser.add_subparsers(dest="command", required=True)

    gen = sub.add_parser("generate-key", help="create a new backup key file (owner-only)")
    gen.add_argument("path", type=Path)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--key-file", type=Path, help="backup key file (else WI_BACKUP_KEY_FILE)")
        p.add_argument(
            "--pg-exec",
            help='command prefix for pg tools, e.g. "docker compose exec -T postgres"',
        )
        p.add_argument("--database-url", help="SQLAlchemy URL (else WI_DATABASE_URL)")

    backup = sub.add_parser("backup", help="write a new encrypted archive")
    backup.add_argument("--output-dir", type=Path, help="else WI_BACKUP_DIR")
    common(backup)

    verify = sub.add_parser("verify", help="decrypt and verify an archive without restoring")
    verify.add_argument("archive", type=Path)
    verify.add_argument("--key-file", type=Path)

    restore = sub.add_parser("restore", help="restore into an EMPTY database + blob directory")
    restore.add_argument("archive", type=Path)
    restore.add_argument("--blob-dir", type=Path, help="else WI_BLOB_DIR")
    common(restore)
    return parser


def main(argv: Sequence[str] | None = None, settings: Settings | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "generate-key":
        try:
            write_key_file(args.path)
        except FileExistsError:
            _say("refusing to overwrite an existing key file", file=sys.stderr)
            return 2
        _say("wrote a new backup key; keep it apart from the backups and the blob key")
        return 0
    settings = settings or Settings()
    if getattr(args, "pg_exec", None):
        settings = settings.model_copy(update={"backup_pg_exec": shlex.split(args.pg_exec)})
    try:
        if args.command == "backup":
            result = run_configured_backup(
                settings,
                output_dir=args.output_dir,
                key_file=args.key_file,
                database_url=args.database_url,
            )
            blobs = sum(1 for f in result.manifest["files"] if f["path"].startswith("blobs/"))
            _say(f"backup written: {result.path.name} ({blobs} source blobs)")
        elif args.command == "verify":
            manifest = verify_backup(args.archive, load_backup_key(settings, args.key_file))
            _say(
                f"ok: created {manifest.get('created_at')}, "
                f"revision {manifest.get('alembic_revision')}, {len(manifest['files'])} files"
            )
        else:
            restored = run_configured_restore(
                settings,
                args.archive,
                key_file=args.key_file,
                database_url=args.database_url,
                blob_dir=args.blob_dir,
            )
            _say(
                f"restored revision {restored.alembic_revision} with "
                f"{restored.blobs_written}/{restored.blob_count} blobs; now run "
                "`alembic upgrade head` against the restored database"
            )
            for warning in restored.warnings:
                _say(f"warning: {warning}", file=sys.stderr)
    except BackupError as exc:
        _say(f"error: {exc.code}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
