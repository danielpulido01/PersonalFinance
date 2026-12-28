"""Private files are written the same safe way everywhere: hidden temp file, fsync, rename.

Covers stored blobs, backup archives and restored blobs. All contents are synthetic bytes.
"""

from __future__ import annotations

import os
import secrets
import stat
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from app.backup import archive
from app.core.storage import BlobStore

BLOB_KEY = b"\x01" * 32
BACKUP_KEY = b"\x02" * 32
UNUSED_DB = "postgresql+psycopg://wi:wi@127.0.0.1:1/unused"
BLOB_ID = "ab" + "0" * 30
IS_POSIX = sys.platform != "win32"

#: Writes one private file below the given directory and returns its final path.
Writer = Callable[[Path], Path]


def _store_blob(root: Path) -> Path:
    blob_id = BlobStore(root, BLOB_KEY).put(b"synthetic statement")
    return root / blob_id[:2] / blob_id


def _create_backup(root: Path) -> Path:
    return archive.create_backup(
        database_url=UNUSED_DB,
        backup_key=BACKUP_KEY,
        blob_dir=root.parent / "no-blobs",
        output_dir=root,
    ).path


def _restore_blob(root: Path) -> Path:
    source = root.parent / "restore-source"
    source.write_bytes(b"synthetic ciphertext")
    archive._write_blob(root, BLOB_ID, source)
    return root / BLOB_ID[:2] / BLOB_ID


@pytest.fixture(autouse=True)
def _no_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_dump(_conn: object, target: Path, **_kw: object) -> None:
        target.write_bytes(b"PGDMP synthetic dump")

    monkeypatch.setattr(archive, "pg_dump", fake_dump)
    monkeypatch.setattr(archive, "database_info", lambda *_a, **_kw: (None, "17"))


writers = pytest.mark.parametrize("write", [_store_blob, _create_backup, _restore_blob])


def _files(root: Path) -> list[Path]:
    return [p for p in root.rglob("*") if p.is_file()]


@writers
def test_synced_before_an_atomic_rename_in_the_same_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, write: Writer
) -> None:
    root = tmp_path / "private"
    events: list[str] = []
    synced: list[tuple[int, int]] = []
    real_fsync, real_replace = os.fsync, os.replace

    def fsync(fd: int) -> None:
        real_fsync(fd)
        info = os.fstat(fd)
        synced.append((info.st_ino, info.st_size))
        events.append("fsync")

    def replace(src: Path, dst: Path) -> None:
        source, target = Path(src), Path(dst)
        assert source.parent == target.parent
        assert source.name.startswith(".")
        assert not target.exists()
        info = source.stat()
        assert synced == [(info.st_ino, info.st_size)]  # everything written was synced
        if IS_POSIX:
            assert stat.S_IMODE(info.st_mode) == 0o600
        real_replace(src, dst)
        events.append("replace")

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "replace", replace)
    path = write(root)
    assert events == ["fsync", "replace"]
    assert _files(root) == [path]


@writers
@pytest.mark.parametrize("step", ["fsync", "replace"])
def test_a_failed_write_leaves_nothing_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, write: Writer, step: str
) -> None:
    def fail(*_args: object) -> None:
        raise OSError("synthetic disk failure")

    monkeypatch.setattr(os, step, fail)
    with pytest.raises(OSError, match="synthetic disk failure"):
        write(tmp_path / "private")
    assert _files(tmp_path / "private") == []


@writers
def test_an_existing_temp_file_is_never_reused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, write: Writer
) -> None:
    """The temp file is created exclusively, so a planted file or link is not written through."""
    monkeypatch.setattr(secrets, "token_hex", lambda n: "0" * (2 * n))
    planted: list[Path] = []
    real_open = os.open

    def open_after_planting(
        path: str | Path, flags: int, mode: int = 0o777, *, dir_fd: int | None = None
    ) -> int:
        if Path(path).name.startswith(".") and not planted:
            planted.append(Path(path))
            Path(path).write_bytes(b"planted")
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", open_after_planting)
    with pytest.raises(FileExistsError):
        write(tmp_path / "private")
    assert [p.read_bytes() for p in _files(tmp_path / "private")] == [b"planted"]


@pytest.mark.skipif(not IS_POSIX, reason="POSIX permission bits")
@writers
@pytest.mark.parametrize("umask", [0o000, 0o022, 0o077])
def test_owner_only_whatever_the_umask(tmp_path: Path, write: Writer, umask: int) -> None:
    root = tmp_path / "private"
    previous = os.umask(umask)
    try:
        path = write(root)
    finally:
        os.umask(previous)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(root.stat().st_mode) == 0o700


def test_backup_reads_blobs_from_where_the_store_writes_them(tmp_path: Path) -> None:
    """Backup and restore use the store's folder layout, so a stored blob survives a round trip."""
    store = BlobStore(tmp_path / "blobs", BLOB_KEY)
    blob_id = store.put(b"synthetic statement")
    (store.root / "ab").mkdir(exist_ok=True)
    (store.root / "ab" / f".{BLOB_ID}.0000.tmp").write_bytes(b"left over")
    (store.root / "stray.txt").write_bytes(b"stray")
    result = archive.create_backup(
        database_url=UNUSED_DB,
        backup_key=BACKUP_KEY,
        blob_dir=store.root,
        output_dir=tmp_path / "backups",
    )
    members = [f["path"] for f in result.manifest["files"]]
    # The names inside an archive are part of its format: old backups must stay readable.
    assert members == ["db/database.dump", f"blobs/{blob_id[:2]}/{blob_id}"]

    restored = BlobStore(tmp_path / "restored", BLOB_KEY)
    source = store.root / blob_id[:2] / blob_id
    archive._write_blob(restored.root, blob_id, source)
    assert restored.get(blob_id) == b"synthetic statement"
