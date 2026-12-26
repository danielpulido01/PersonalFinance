"""Encrypted backup archives: ``pg_dump`` + private encrypted blobs + manifest.

Archive = AES-256-GCM chunked stream (:mod:`app.backup.crypto`, SEPARATE backup key) of a tar:

* ``db/database.dump`` - ``pg_dump --format=custom`` of the whole database;
* ``blobs/<xx>/<blob id>`` - the private source blobs exactly as stored (still encrypted with the
  blob key, which is never part of a backup);
* ``manifest.json`` (last member, so everything streams) - format version, app version, Alembic
  revision, server version, the blob-key fingerprint, and the size + SHA-256 of every member.

Restore authenticates and decrypts into a private temp directory, verifies the manifest and every
file hash, checks the schema revision is known and the target database is empty, and only then
runs ``pg_restore`` in a single transaction and writes blobs. Any failure before that point
changes nothing; a failing ``pg_restore`` rolls back.

Plaintext (the dump) exists only inside a temp directory (``0700`` where supported) for the
duration of a backup/restore and is removed afterwards.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import secrets
import tarfile
import tempfile
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, text

from app import __version__
from app.backup.crypto import EncryptingWriter, decrypt_stream
from app.backup.errors import (
    BackupError,
    BackupIncompatibleError,
    BackupManifestError,
    BackupNotFoundError,
    RestoreTargetNotEmptyError,
)
from app.backup.pgtools import PgConnection, pg_dump, pg_restore, psql_scalar

FORMAT = "wi-backup"
FORMAT_VERSION = 1
ARCHIVE_SUFFIX = ".wibk"
MANIFEST_MEMBER = "manifest.json"
DB_MEMBER = "db/database.dump"
MAX_MANIFEST_BYTES = 64 * 1024 * 1024
APP_SCHEMAS = ("private", "market", "research", "ops")
_BLOB_ID = re.compile(r"^[0-9a-f]{32}$")
_BLOB_MEMBER = re.compile(r"^blobs/([0-9a-f]{2})/([0-9a-f]{32})$")
_ARCHIVE_NAME = re.compile(r"^wi-backup-\d{8}T\d{6}Z-[0-9a-f]{8}\.wibk$")
DIR_MODE = 0o700
FILE_MODE = 0o600


@dataclass(frozen=True)
class BackupResult:
    path: Path
    manifest: dict[str, Any]


@dataclass(frozen=True)
class RestoreResult:
    alembic_revision: str | None
    blob_count: int
    blobs_written: int
    blob_key_matches: bool | None
    created_at: str
    warnings: list[str] = field(default_factory=list)


def is_archive_name(name: str) -> bool:
    return bool(_ARCHIVE_NAME.fullmatch(name))


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _mkdir_private(path: Path) -> None:
    path.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
    with contextlib.suppress(OSError, NotImplementedError):
        path.chmod(DIR_MODE)


def _iter_blobs(blob_dir: Path) -> Iterator[tuple[str, Path]]:
    """Every stored blob (``<root>/<xx>/<id>``); temp files and strays are skipped."""
    if not blob_dir.is_dir():
        return
    for shard in sorted(blob_dir.iterdir()):
        if not (shard.is_dir() and re.fullmatch(r"[0-9a-f]{2}", shard.name)):
            continue
        for path in sorted(shard.iterdir()):
            if path.is_file() and _BLOB_ID.fullmatch(path.name) and path.name[:2] == shard.name:
                yield path.name, path


def database_info(database_url: str, pg_prefix: Sequence[str] = ()) -> tuple[str | None, str]:
    """``(alembic revision or None, server_version)`` of a database.

    With a ``pg_prefix`` (Compose: the database has no host port) the queries run through
    ``psql`` inside the container instead of a direct connection from this process.
    """
    if pg_prefix:
        conn_info = PgConnection.from_url(database_url)
        server_version = psql_scalar(conn_info, "SHOW server_version", prefix=pg_prefix) or ""
        revision = psql_scalar(
            conn_info,
            "SELECT CASE WHEN to_regclass('public.alembic_version') IS NULL THEN NULL "
            "ELSE (SELECT version_num FROM public.alembic_version LIMIT 1) END",
            prefix=pg_prefix,
        )
        return revision, server_version
    engine = create_engine(database_url, hide_parameters=True)
    try:
        with engine.connect() as conn:
            server_version = str(conn.execute(text("SHOW server_version")).scalar_one())
            has_table = conn.execute(text("SELECT to_regclass('public.alembic_version')")).scalar()
            revision = (
                conn.execute(text("SELECT version_num FROM public.alembic_version")).scalar()
                if has_table
                else None
            )
    finally:
        engine.dispose()
    return (str(revision) if revision is not None else None), server_version


def _tarinfo(name: str, size: int, mtime: int) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.size = size
    info.mode = FILE_MODE
    info.mtime = mtime
    return info


def create_backup(
    *,
    database_url: str,
    backup_key: bytes,
    blob_dir: Path,
    output_dir: Path,
    pg_prefix: Sequence[str] = (),
    blob_key_fingerprint: str | None = None,
    now: datetime | None = None,
) -> BackupResult:
    """Write a new encrypted archive into ``output_dir`` and return its path and manifest."""
    created = (now or datetime.now(UTC)).astimezone(UTC)
    mtime = int(created.timestamp())
    _mkdir_private(output_dir)
    name = f"wi-backup-{created:%Y%m%dT%H%M%SZ}-{secrets.token_hex(4)}{ARCHIVE_SUFFIX}"
    final = output_dir / name
    part = output_dir / f".{name}.part"
    with tempfile.TemporaryDirectory(prefix="wi-backup-") as tmp:
        dump = Path(tmp) / "database.dump"
        pg_dump(PgConnection.from_url(database_url), dump, prefix=pg_prefix)
        revision, server_version = database_info(database_url, pg_prefix)
        files: list[dict[str, Any]] = []
        fd = os.open(
            part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), FILE_MODE
        )
        try:
            with os.fdopen(fd, "wb") as sink:
                writer = EncryptingWriter(sink, backup_key)
                with tarfile.open(fileobj=writer, mode="w|", format=tarfile.PAX_FORMAT) as tar:  # type: ignore[call-overload]
                    size = dump.stat().st_size
                    files.append({"path": DB_MEMBER, "bytes": size, "sha256": _sha256_file(dump)})
                    with dump.open("rb") as fh:
                        tar.addfile(_tarinfo(DB_MEMBER, size, mtime), fh)
                    for blob_id, path in _iter_blobs(blob_dir):
                        data = path.read_bytes()  # one read: the hash matches what is archived
                        member = f"blobs/{blob_id[:2]}/{blob_id}"
                        files.append(
                            {
                                "path": member,
                                "bytes": len(data),
                                "sha256": hashlib.sha256(data).hexdigest(),
                            }
                        )
                        tar.addfile(_tarinfo(member, len(data), mtime), io.BytesIO(data))
                    manifest: dict[str, Any] = {
                        "format": FORMAT,
                        "format_version": FORMAT_VERSION,
                        "created_at": created.isoformat(),
                        "app_version": __version__,
                        "alembic_revision": revision,
                        "postgres_server_version": server_version,
                        "dump_format": "pg_dump-custom",
                        "blob_key_fingerprint": blob_key_fingerprint,
                        "files": files,
                    }
                    raw = json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8")
                    tar.addfile(_tarinfo(MANIFEST_MEMBER, len(raw), mtime), io.BytesIO(raw))
                writer.close()
                sink.flush()
                os.fsync(sink.fileno())
            os.replace(part, final)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                part.unlink()
            raise
    with contextlib.suppress(OSError, NotImplementedError):
        final.chmod(FILE_MODE)
    return BackupResult(path=final, manifest=manifest)


# --------------------------------------------------------------------------------- restore


@dataclass(frozen=True)
class VerifiedArchive:
    manifest: dict[str, Any]
    dump: Path
    blobs: list[tuple[str, Path]]


def _decrypt_to(archive: Path, backup_key: bytes, out: Path) -> None:
    try:
        source = archive.open("rb")
    except FileNotFoundError as exc:
        raise BackupNotFoundError from exc
    except IsADirectoryError as exc:
        raise BackupNotFoundError from exc
    with source, out.open("xb") as sink:
        decrypt_stream(source, sink, backup_key)


def _extract_verified(plain_tar: Path, workdir: Path) -> VerifiedArchive:
    extracted: dict[str, tuple[Path, int, str]] = {}
    manifest_raw: bytes | None = None
    try:
        with tarfile.open(plain_tar, mode="r:") as tar:
            for index, member in enumerate(tar):
                name = member.name
                duplicate = name in extracted or (
                    name == MANIFEST_MEMBER and manifest_raw is not None
                )
                if not member.isreg() or duplicate:
                    raise BackupManifestError("backup_unexpected_file")
                fh = tar.extractfile(member)
                if fh is None:  # pragma: no cover - regular files always have data
                    raise BackupManifestError("backup_unexpected_file")
                if name == MANIFEST_MEMBER:
                    if member.size > MAX_MANIFEST_BYTES:
                        raise BackupManifestError
                    manifest_raw = fh.read()
                    continue
                if name != DB_MEMBER and not _BLOB_MEMBER.fullmatch(name):
                    raise BackupManifestError("backup_unexpected_file")
                target = workdir / f"m{index}"  # never a path taken from the archive
                digest = hashlib.sha256()
                size = 0
                with target.open("xb") as out:
                    for block in iter(lambda: fh.read(1024 * 1024), b""):  # noqa: B023
                        digest.update(block)
                        size += len(block)
                        out.write(block)
                extracted[name] = (target, size, digest.hexdigest())
    except tarfile.TarError as exc:
        raise BackupManifestError from exc
    if manifest_raw is None:
        raise BackupManifestError("backup_file_missing")
    try:
        manifest = json.loads(manifest_raw)
    except (ValueError, UnicodeDecodeError) as exc:
        raise BackupManifestError from exc
    if not isinstance(manifest, dict) or manifest.get("format") != FORMAT:
        raise BackupManifestError
    if manifest.get("format_version") != FORMAT_VERSION:
        raise BackupIncompatibleError
    files = manifest.get("files")
    if not isinstance(files, list):
        raise BackupManifestError
    listed: set[str] = set()
    for entry in files:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise BackupManifestError
        path = entry["path"]
        listed.add(path)
        got = extracted.get(path)
        if got is None:
            raise BackupManifestError("backup_file_missing")
        if got[1] != entry.get("bytes") or got[2] != entry.get("sha256"):
            raise BackupManifestError("backup_file_tampered")
    if DB_MEMBER not in listed:
        raise BackupManifestError("backup_file_missing")
    if set(extracted) - listed:
        raise BackupManifestError("backup_unexpected_file")
    blobs = []
    for name, (path, _, _) in extracted.items():
        match = _BLOB_MEMBER.fullmatch(name)
        if match:
            shard, blob_id = match.groups()
            if blob_id[:2] != shard:
                raise BackupManifestError("backup_unexpected_file")
            blobs.append((blob_id, path))
    return VerifiedArchive(manifest=manifest, dump=extracted[DB_MEMBER][0], blobs=sorted(blobs))


def verify_backup(archive: Path, backup_key: bytes) -> dict[str, Any]:
    """Decrypt and fully verify an archive without restoring it; returns its manifest."""
    with tempfile.TemporaryDirectory(prefix="wi-verify-") as tmp:
        plain = Path(tmp) / "archive.tar"
        _decrypt_to(archive, backup_key, plain)
        work = Path(tmp) / "files"
        work.mkdir()
        return _extract_verified(plain, work).manifest


def known_revisions() -> frozenset[str] | None:
    """Alembic revisions this code knows (None if the migrations directory is not shipped)."""
    migrations = Path(__file__).resolve().parents[2] / "migrations"
    if not (migrations / "env.py").is_file():
        return None
    from alembic.script import ScriptDirectory

    script = ScriptDirectory(str(migrations))
    return frozenset(rev.revision for rev in script.walk_revisions())


# Constant query (the schema names are fixed literals), usable through psql in prefix mode.
_TARGET_TABLES_SQL = (
    "SELECT count(*) FROM information_schema.tables "
    "WHERE table_schema IN ('private', 'market', 'research', 'ops') "
    "OR (table_schema = 'public' AND table_name = 'alembic_version')"
)


def _assert_target_empty(database_url: str, pg_prefix: Sequence[str] = ()) -> None:
    if pg_prefix:
        value = psql_scalar(
            PgConnection.from_url(database_url), _TARGET_TABLES_SQL, prefix=pg_prefix
        )
        count = int(value or "0")
    else:
        engine = create_engine(database_url, hide_parameters=True)
        try:
            with engine.connect() as conn:
                count = conn.execute(text(_TARGET_TABLES_SQL)).scalar_one()
        finally:
            engine.dispose()
    if count:
        raise RestoreTargetNotEmptyError


def _plan_blobs(blob_dir: Path, blobs: list[tuple[str, Path]]) -> list[tuple[str, Path]]:
    """Blobs still to write; an existing blob with different content is a conflict."""
    todo = []
    for blob_id, source in blobs:
        target = blob_dir / blob_id[:2] / blob_id
        if target.exists():
            if _sha256_file(target) != _sha256_file(source):
                raise RestoreTargetNotEmptyError("restore_blob_conflict")
            continue
        todo.append((blob_id, source))
    return todo


def _write_blob(blob_dir: Path, blob_id: str, source: Path) -> None:
    shard = blob_dir / blob_id[:2]
    _mkdir_private(blob_dir)
    _mkdir_private(shard)
    tmp = shard / f".{blob_id}.{secrets.token_hex(4)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), FILE_MODE)
    try:
        with os.fdopen(fd, "wb") as out, source.open("rb") as src:
            for block in iter(lambda: src.read(1024 * 1024), b""):
                out.write(block)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, shard / blob_id)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()
        raise


def restore_backup(
    *,
    archive: Path,
    backup_key: bytes,
    database_url: str,
    blob_dir: Path,
    pg_prefix: Sequence[str] = (),
    revisions: frozenset[str] | None = None,
    blob_key_fingerprint: str | None = None,
) -> RestoreResult:
    """Verify ``archive`` completely, then restore it into an EMPTY database + blob directory."""
    if not archive.is_file():
        raise BackupNotFoundError
    with tempfile.TemporaryDirectory(prefix="wi-restore-") as tmp:
        plain = Path(tmp) / "archive.tar"
        _decrypt_to(archive, backup_key, plain)
        work = Path(tmp) / "files"
        work.mkdir()
        verified = _extract_verified(plain, work)
        plain.unlink()
        manifest = verified.manifest
        revision = manifest.get("alembic_revision")
        if revision is not None and not isinstance(revision, str):
            raise BackupManifestError
        if revisions is not None and revision is not None and revision not in revisions:
            raise BackupIncompatibleError
        _assert_target_empty(database_url, pg_prefix)
        todo = _plan_blobs(blob_dir, verified.blobs)
        pg_restore(PgConnection.from_url(database_url), verified.dump, prefix=pg_prefix)
        for blob_id, source in todo:
            _write_blob(blob_dir, blob_id, source)
    warnings: list[str] = []
    recorded = manifest.get("blob_key_fingerprint")
    matches: bool | None = None
    if recorded is not None and blob_key_fingerprint is not None:
        matches = recorded == blob_key_fingerprint
        if not matches:
            warnings.append("blob_key_mismatch")
    return RestoreResult(
        alembic_revision=revision,
        blob_count=len(verified.blobs),
        blobs_written=len(todo),
        blob_key_matches=matches,
        created_at=str(manifest.get("created_at")),
        warnings=warnings,
    )


__all__ = [
    "ARCHIVE_SUFFIX",
    "BackupError",
    "BackupResult",
    "RestoreResult",
    "create_backup",
    "database_info",
    "is_archive_name",
    "known_revisions",
    "restore_backup",
    "verify_backup",
]
