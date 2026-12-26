"""Backup keys, archive verification, pg tool commands and purge safety (no DB, synthetic)."""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
from pathlib import Path

import pytest
from pydantic import SecretStr

from app.backup import archive
from app.backup.archive import is_archive_name, restore_backup, verify_backup
from app.backup.crypto import EncryptingWriter
from app.backup.errors import (
    BackupDecryptionError,
    BackupIncompatibleError,
    BackupKeyInvalidError,
    BackupKeyMissingError,
    BackupKeyUnsafeError,
    BackupLocationError,
    BackupManifestError,
    BackupNotFoundError,
    PgToolError,
)
from app.backup.keys import check_backup_dir, key_fingerprint, load_backup_key
from app.backup.pgtools import PgConnection, _command, pg_dump
from app.backup.purge import _clear_directory, _delete_backups, check_purge_locations
from app.core.config import Settings
from app.core.storage import decode_key, generate_key, write_key_file

KEY = decode_key(generate_key())
UNUSED_DB = "postgresql+psycopg://wi:wi@127.0.0.1:1/unused"


def _settings(tmp_path: Path, **kw: object) -> Settings:
    values: dict[str, object] = {
        "env": "test",
        "database_url": SecretStr(UNUSED_DB),
        "blob_dir": tmp_path / "blobs",
        "public_blob_dir": tmp_path / "public",
        "backup_dir": tmp_path / "backups",
        "private_cache_dir": tmp_path / "cache",
        "model_artifact_dir": tmp_path / "models",
        **kw,
    }
    return Settings(_env_file=None, **values)  # type: ignore[call-arg, arg-type]


# --------------------------------------------------------------------------------- keys


def test_backup_key_missing_invalid_and_loaded(tmp_path: Path) -> None:
    with pytest.raises(BackupKeyMissingError):
        load_backup_key(_settings(tmp_path))
    with pytest.raises(BackupKeyMissingError):
        load_backup_key(_settings(tmp_path, backup_key_file=tmp_path / "keys" / "absent.key"))
    bad = tmp_path / "bad.key"
    bad.write_text("not-a-key")
    with pytest.raises(BackupKeyInvalidError):
        load_backup_key(_settings(tmp_path, backup_key_file=bad))
    good = tmp_path / "keys" / "backup.key"
    write_key_file(good)
    assert len(load_backup_key(_settings(tmp_path, backup_key_file=good))) == 32
    env_key = generate_key()
    assert load_backup_key(_settings(tmp_path, backup_key=SecretStr(env_key))) == decode_key(
        env_key
    )


def test_backup_key_must_differ_from_blob_key_and_live_outside_data_dirs(tmp_path: Path) -> None:
    shared = generate_key()
    with pytest.raises(BackupKeyUnsafeError):
        load_backup_key(
            _settings(tmp_path, backup_key=SecretStr(shared), blob_key=SecretStr(shared))
        )
    inside = tmp_path / "backups" / "backup.key"
    write_key_file(inside)
    with pytest.raises(BackupKeyUnsafeError):
        load_backup_key(_settings(tmp_path, backup_key_file=inside))


def test_backup_dir_may_not_overlap_blob_dirs(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    assert check_backup_dir(settings) == tmp_path / "backups"
    for bad in (tmp_path / "blobs" / "bk", tmp_path, tmp_path / "public"):
        with pytest.raises(BackupLocationError):
            check_backup_dir(settings, bad)


def test_key_fingerprint_is_stable_and_not_the_key() -> None:
    assert key_fingerprint(KEY) == key_fingerprint(KEY)
    assert key_fingerprint(KEY) != key_fingerprint(decode_key(generate_key()))
    assert KEY.hex()[:16] != key_fingerprint(KEY)


# ------------------------------------------------------------------------------ archive


def _member(name: str, data: bytes) -> tuple[tarfile.TarInfo, io.BytesIO]:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    return info, io.BytesIO(data)


def _archive(
    tmp_path: Path,
    members: dict[str, bytes],
    manifest_files: list[dict[str, object]] | None = None,
    *,
    key: bytes = KEY,
    format_version: int = 1,
) -> Path:
    if manifest_files is None:
        manifest_files = [
            {"path": n, "bytes": len(d), "sha256": hashlib.sha256(d).hexdigest()}
            for n, d in members.items()
        ]
    manifest = {
        "format": "wi-backup",
        "format_version": format_version,
        "created_at": "2026-01-01T00:00:00+00:00",
        "alembic_revision": "0005_research_filing_index",
        "files": manifest_files,
    }
    path = tmp_path / "synthetic.wibk"
    with path.open("wb") as sink:
        writer = EncryptingWriter(sink, key, chunk_size=128)
        with tarfile.open(fileobj=writer, mode="w|") as tar:  # type: ignore[call-overload]
            for name, data in members.items():
                tar.addfile(*_member(name, data))
            tar.addfile(*_member("manifest.json", json.dumps(manifest).encode()))
        writer.close()
    return path


BLOB = "blobs/ab/" + "ab" + "0" * 30
GOOD = {"db/database.dump": b"PGDMP synthetic dump", BLOB: b"synthetic ciphertext"}


def test_verify_accepts_a_consistent_archive(tmp_path: Path) -> None:
    manifest = verify_backup(_archive(tmp_path, GOOD), KEY)
    assert {f["path"] for f in manifest["files"]} == set(GOOD)


def test_wrong_key_and_missing_archive(tmp_path: Path) -> None:
    path = _archive(tmp_path, GOOD)
    with pytest.raises(BackupDecryptionError):
        verify_backup(path, decode_key(generate_key()))
    with pytest.raises(BackupNotFoundError):
        verify_backup(tmp_path / "nope.wibk", KEY)


def test_file_listed_in_manifest_but_missing(tmp_path: Path) -> None:
    files = [
        {"path": n, "bytes": len(d), "sha256": hashlib.sha256(d).hexdigest()}
        for n, d in GOOD.items()
    ]
    path = _archive(tmp_path, {"db/database.dump": GOOD["db/database.dump"]}, files)
    with pytest.raises(BackupManifestError) as info:
        verify_backup(path, KEY)
    assert info.value.code == "backup_file_missing"


def test_file_with_wrong_hash(tmp_path: Path) -> None:
    files = [{"path": n, "bytes": len(d), "sha256": "0" * 64} for n, d in GOOD.items()]
    with pytest.raises(BackupManifestError) as info:
        verify_backup(_archive(tmp_path, GOOD, files), KEY)
    assert info.value.code == "backup_file_tampered"


@pytest.mark.parametrize("name", ["../escape", "blobs/zz/evil", "/abs/path", "extra.txt"])
def test_unexpected_or_traversal_member_names_are_rejected(tmp_path: Path, name: str) -> None:
    with pytest.raises(BackupManifestError):
        verify_backup(_archive(tmp_path, {**GOOD, name: b"x"}), KEY)
    assert not (tmp_path.parent / "escape").exists()


def test_unknown_format_version(tmp_path: Path) -> None:
    with pytest.raises(BackupIncompatibleError):
        verify_backup(_archive(tmp_path, GOOD, format_version=99), KEY)


def test_restore_fails_before_touching_the_database(tmp_path: Path) -> None:
    """Wrong key / unknown revision fail before any DB connection (the URL is unreachable)."""
    path = _archive(tmp_path, GOOD)
    with pytest.raises(BackupDecryptionError):
        restore_backup(
            archive=path,
            backup_key=decode_key(generate_key()),
            database_url=UNUSED_DB,
            blob_dir=tmp_path / "out",
        )
    with pytest.raises(BackupIncompatibleError):
        restore_backup(
            archive=path,
            backup_key=KEY,
            database_url=UNUSED_DB,
            blob_dir=tmp_path / "out",
            revisions=frozenset({"some_other_revision"}),
        )
    assert not (tmp_path / "out").exists()


def test_known_revisions_include_the_initial_schema() -> None:
    revisions = archive.known_revisions()
    assert revisions is not None and any(r.startswith("0001") for r in revisions)


def test_archive_names() -> None:
    assert is_archive_name("wi-backup-20260101T000000Z-0123abcd.wibk")
    assert not is_archive_name("notes.wibk")


# ------------------------------------------------------------------------------ pg tools


def test_local_command_keeps_password_out_of_argv() -> None:
    conn = PgConnection.from_url("postgresql+psycopg://wi:synthetic-pw@db.local:5544/wi_db")
    args, env = _command("pg_dump", conn, (), ["--format=custom"])
    assert "synthetic-pw" not in " ".join(args)
    assert env["PGPASSWORD"] == "synthetic-pw"
    assert args[:2] == ["pg_dump", "--format=custom"]
    assert args[args.index("--host") : args.index("--host") + 2] == ["--host", "db.local"]
    assert args[-2:] == ["--dbname", "wi_db"]


def test_prefix_command_uses_container_socket() -> None:
    conn = PgConnection.from_url("postgresql+psycopg://wi:synthetic-pw@postgres:5432/wi_db")
    args, env = _command("pg_restore", conn, ("docker", "exec", "-i", "c1"), [])
    assert args[:5] == ["docker", "exec", "-i", "c1", "pg_restore"]
    assert "--host" not in args and env.get("PGPASSWORD") != "synthetic-pw"
    assert "synthetic-pw" not in " ".join(args)


def test_missing_tool_is_a_typed_error(tmp_path: Path) -> None:
    conn = PgConnection.from_url(UNUSED_DB)
    with pytest.raises(PgToolError) as info:
        pg_dump(conn, tmp_path / "x.dump", prefix=("wi-definitely-not-a-binary",))
    assert info.value.code == "pg_tool_unavailable"


# --------------------------------------------------------------------------------- purge


def test_clear_directory_and_delete_only_archives(tmp_path: Path) -> None:
    root = tmp_path / "blobs"
    (root / "ab").mkdir(parents=True)
    (root / "ab" / "x").write_bytes(b"1")
    (root / "top").write_bytes(b"2")
    assert _clear_directory(root) == 2
    assert root.is_dir() and not any(root.iterdir())
    assert _clear_directory(tmp_path / "absent") == 0

    backups = tmp_path / "backups"
    backups.mkdir()
    (backups / "wi-backup-20260101T000000Z-0123abcd.wibk").write_bytes(b"x")
    (backups / "keep.txt").write_text("synthetic")
    assert _delete_backups(backups) == 1
    assert [p.name for p in backups.iterdir()] == ["keep.txt"]


def test_purge_refuses_directories_that_would_hit_other_data(tmp_path: Path) -> None:
    check_purge_locations(_settings(tmp_path))
    with pytest.raises(BackupLocationError):
        check_purge_locations(_settings(tmp_path, private_cache_dir=tmp_path))
    key = tmp_path / "cache" / "blob.key"
    with pytest.raises(BackupLocationError):
        check_purge_locations(_settings(tmp_path, blob_key_file=key))


# ----------------------------------------------------------------------------------- CLI


def test_cli_generate_key_verify_and_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from app.backup.cli import main

    key_file = tmp_path / "keys" / "backup.key"
    assert main(["generate-key", str(key_file)]) == 0
    assert main(["generate-key", str(key_file)]) == 2  # never overwrites
    settings = _settings(tmp_path, backup_key_file=key_file)
    path = _archive(tmp_path, GOOD, key=load_backup_key(settings))
    assert main(["verify", str(path)], settings) == 0
    assert "ok:" in capsys.readouterr().out
    other = tmp_path / "other.key"
    write_key_file(other)
    assert main(["verify", str(path), "--key-file", str(other)], settings) == 2
    assert "backup_decryption_failed" in capsys.readouterr().err
    assert main(["backup"], _settings(tmp_path)) == 2
    assert "backup_key_missing" in capsys.readouterr().err
