"""The backup key: separate from the blob key, kept outside the database and the archives."""

from __future__ import annotations

import hashlib
import hmac
from pathlib import Path

from app.backup.errors import (
    BackupKeyInvalidError,
    BackupKeyMissingError,
    BackupKeyUnsafeError,
    BackupLocationError,
)
from app.core.config import Settings
from app.core.storage import StorageError, decode_key, load_blob_key


def is_within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
    except ValueError:
        return False
    return True


def overlaps(a: Path, b: Path) -> bool:
    return is_within(a, b) or is_within(b, a)


def check_backup_dir(settings: Settings, backup_dir: Path | None = None) -> Path:
    """The backup directory may not overlap the private or public blob directories."""
    target = backup_dir if backup_dir is not None else settings.backup_dir
    for other in (settings.blob_dir, settings.public_blob_dir):
        if overlaps(target, other):
            raise BackupLocationError
    return target


def read_key_file(path: Path) -> bytes:
    try:
        encoded = path.read_text(encoding="ascii")
    except FileNotFoundError as exc:
        raise BackupKeyMissingError from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise BackupKeyInvalidError from exc
    try:
        return decode_key(encoded)
    except StorageError as exc:
        raise BackupKeyInvalidError from exc


def load_backup_key(settings: Settings, key_file: Path | None = None) -> bytes:
    """Load the backup key (explicit ``key_file`` > ``backup_key_file`` > ``backup_key``).

    Refuses a key file inside the backup or blob directories and a key equal to the blob key.
    """
    path = key_file if key_file is not None else settings.backup_key_file
    if path is not None:
        for directory in (settings.backup_dir, settings.blob_dir, settings.public_blob_dir):
            if is_within(path, directory):
                raise BackupKeyUnsafeError
        key = read_key_file(path)
    elif settings.backup_key is not None:
        try:
            key = decode_key(settings.backup_key.get_secret_value())
        except StorageError as exc:
            raise BackupKeyInvalidError from exc
    else:
        raise BackupKeyMissingError
    try:
        blob_key: bytes | None = load_blob_key(settings)
    except StorageError:
        blob_key = None
    if blob_key is not None and hmac.compare_digest(blob_key, key):
        raise BackupKeyUnsafeError
    return key


def key_fingerprint(key: bytes) -> str:
    """A short, non-reversible identifier of a key (to detect a mismatched key early)."""
    return hmac.new(key, b"wi-key-fingerprint-v1", hashlib.sha256).hexdigest()[:16]
