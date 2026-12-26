"""Encrypted private blob storage (source statements and other private files).

* AES-256-GCM (``cryptography``) with a fresh random 96-bit nonce per blob.
* The associated data binds each ciphertext to its blob id, so a blob copied/renamed to
  another id fails authentication.
* Blob ids are opaque random hex (128 bits). Original filenames and paths are never stored or
  used on disk; callers keep only the id (``source_file.encrypted_blob_ref``).
* The key comes from ``WI_BLOB_KEY_FILE`` (preferred) or ``WI_BLOB_KEY``: never from the
  database, and the key file may not live inside the blob directory (so blob backups don't carry
  it). A missing, malformed or wrong key fails with a typed :class:`StorageError`; plaintext is
  never returned unless authentication succeeds.
* Directories are created ``0700`` and files ``0600`` where the OS supports POSIX modes
  (on Windows, rely on the user profile ACLs / full-disk encryption).

On-disk format: ``MAGIC (4 bytes) || nonce (12 bytes) || ciphertext || GCM tag (16 bytes)``.

``app.ingestion.staging`` stores uploads here (WI-05); ``app.backup`` backs up, purges and
expires them (WI-25).
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import os
import re
import secrets
import stat
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.core.config import Settings

MAGIC = b"WIB1"
NONCE_BYTES = 12
KEY_BYTES = 32
TAG_BYTES = 16
_AAD_PREFIX = b"wi-blob-v1:"
_BLOB_ID_RE = re.compile(r"^[0-9a-f]{32}$")
DIR_MODE = 0o700
FILE_MODE = 0o600


class StorageError(Exception):
    """Base class. Messages are fixed codes: never paths, key material or contents."""

    code = "storage_error"

    def __init__(self) -> None:
        super().__init__(self.code)


class BlobKeyMissingError(StorageError):
    code = "blob_key_missing"


class BlobKeyInvalidError(StorageError):
    code = "blob_key_invalid"


class BlobKeyLocationError(StorageError):
    """The key file sits inside the blob directory (it would be backed up with the blobs)."""

    code = "blob_key_location_unsafe"


class InvalidBlobIdError(StorageError):
    code = "blob_id_invalid"


class BlobNotFoundError(StorageError):
    code = "blob_not_found"


class BlobDecryptionError(StorageError):
    """Wrong key, tampered/truncated ciphertext or a blob moved to another id."""

    code = "blob_decryption_failed"


def generate_key() -> str:
    """A new random AES-256 key, base64url-encoded (store it in the key file)."""
    return base64.urlsafe_b64encode(secrets.token_bytes(KEY_BYTES)).decode("ascii")


def decode_key(encoded: str) -> bytes:
    try:
        raw = base64.b64decode(encoded.strip().encode("ascii"), altchars=b"-_", validate=True)
    except (binascii.Error, ValueError, UnicodeEncodeError) as exc:
        raise BlobKeyInvalidError from exc
    if len(raw) != KEY_BYTES:
        raise BlobKeyInvalidError
    return raw


def write_key_file(path: Path) -> None:
    """Create a new key file with owner-only permissions (refuses to overwrite)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
    with os.fdopen(fd, "w", encoding="ascii") as fh:
        fh.write(generate_key() + "\n")
    _chmod(path, FILE_MODE)


def load_blob_key(settings: Settings) -> bytes:
    """Load the key from ``blob_key_file`` (preferred) or ``blob_key``."""
    if settings.blob_key_file is not None:
        key_path = settings.blob_key_file
        if _is_within(key_path, settings.blob_dir):
            raise BlobKeyLocationError
        try:
            encoded = key_path.read_text(encoding="ascii")
        except FileNotFoundError as exc:
            raise BlobKeyMissingError from exc
        except (OSError, UnicodeDecodeError) as exc:
            raise BlobKeyInvalidError from exc
        return decode_key(encoded)
    if settings.blob_key is not None:
        return decode_key(settings.blob_key.get_secret_value())
    raise BlobKeyMissingError


def open_blob_store(settings: Settings) -> BlobStore:
    return BlobStore(settings.blob_dir, load_blob_key(settings))


class BlobStore:
    def __init__(self, root: Path, key: bytes) -> None:
        if len(key) != KEY_BYTES:
            raise BlobKeyInvalidError
        self.root = root
        self._aead = AESGCM(key)

    # -- public API ------------------------------------------------------------------------

    def put(self, data: bytes) -> str:
        """Encrypt and store ``data``; returns the new opaque blob id."""
        blob_id = secrets.token_hex(16)
        nonce = secrets.token_bytes(NONCE_BYTES)
        sealed = MAGIC + nonce + self._aead.encrypt(nonce, data, _aad(blob_id))
        path = self._path(blob_id)
        _ensure_dir(self.root)
        _ensure_dir(path.parent)
        tmp = path.with_name(f".{blob_id}.{secrets.token_hex(4)}.tmp")
        fd = os.open(
            tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), FILE_MODE
        )
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(sealed)
                fh.flush()
                os.fsync(fh.fileno())
            _chmod(tmp, FILE_MODE)
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                tmp.unlink()
            raise
        return blob_id

    def get(self, blob_id: str) -> bytes:
        """Decrypt and return a blob; raises a :class:`StorageError` subclass on any failure."""
        path = self._path(blob_id)
        try:
            sealed = path.read_bytes()
        except FileNotFoundError as exc:
            raise BlobNotFoundError from exc
        header = len(MAGIC) + NONCE_BYTES
        if len(sealed) < header + TAG_BYTES or not sealed.startswith(MAGIC):
            raise BlobDecryptionError
        nonce = sealed[len(MAGIC) : header]
        try:
            return self._aead.decrypt(nonce, sealed[header:], _aad(blob_id))
        except InvalidTag as exc:
            raise BlobDecryptionError from exc

    def exists(self, blob_id: str) -> bool:
        return self._path(blob_id).is_file()

    def delete(self, blob_id: str) -> bool:
        """Remove a blob; returns False if it did not exist."""
        try:
            self._path(blob_id).unlink()
        except FileNotFoundError:
            return False
        return True

    # -- internals -------------------------------------------------------------------------

    def _path(self, blob_id: str) -> Path:
        if not isinstance(blob_id, str) or not _BLOB_ID_RE.fullmatch(blob_id):
            raise InvalidBlobIdError
        return self.root / blob_id[:2] / blob_id


def _aad(blob_id: str) -> bytes:
    return _AAD_PREFIX + blob_id.encode("ascii")


def _ensure_dir(path: Path) -> None:
    path.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
    _chmod(path, DIR_MODE)


def _chmod(path: Path, mode: int) -> None:
    """Best-effort permission hardening (no-op where POSIX modes are unsupported)."""
    with contextlib.suppress(OSError, NotImplementedError):
        current = stat.S_IMODE(path.stat().st_mode)
        if current != mode:
            path.chmod(mode)


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
    except ValueError:
        return False
    return True
