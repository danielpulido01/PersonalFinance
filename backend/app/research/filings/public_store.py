"""Content-addressed store for *public* source documents (SEC filing HTML).

Public documents are stored as-is (no encryption: they are public) under
``settings.public_blob_dir``, which must be separate from the private encrypted blob directory
(``settings.blob_dir``): neither may contain the other, so a public export/cleanup can never
touch private blobs and private backups never mix in public copies.

References look like ``sha256:<64 hex>``; :meth:`PublicBlobStore.get` re-verifies the hash.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import secrets
from pathlib import Path

from app.core.config import Settings

_REF_RE = re.compile(r"^sha256:([0-9a-f]{64})$")


class PublicStoreError(Exception):
    code = "public_store_error"

    def __init__(self) -> None:
        super().__init__(self.code)


class PublicStoreLocationError(PublicStoreError):
    """The public directory overlaps the private blob directory."""

    code = "public_store_location_unsafe"


class PublicBlobNotFoundError(PublicStoreError):
    code = "public_blob_not_found"


class PublicBlobCorruptError(PublicStoreError):
    code = "public_blob_corrupt"


class InvalidPublicRefError(PublicStoreError):
    code = "public_blob_ref_invalid"


def _overlaps(a: Path, b: Path) -> bool:
    ra, rb = a.resolve(), b.resolve()
    return ra == rb or ra.is_relative_to(rb) or rb.is_relative_to(ra)


def open_public_store(settings: Settings) -> PublicBlobStore:
    if _overlaps(settings.public_blob_dir, settings.blob_dir):
        raise PublicStoreLocationError
    return PublicBlobStore(settings.public_blob_dir)


class PublicBlobStore:
    def __init__(self, root: Path) -> None:
        self.root = root

    def put(self, data: bytes) -> str:
        """Store ``data`` (idempotent) and return its ``sha256:`` reference."""
        digest = hashlib.sha256(data).hexdigest()
        path = self._path(digest)
        if path.is_file():
            return f"sha256:{digest}"
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{digest}.{secrets.token_hex(4)}.tmp")
        try:
            with open(tmp, "xb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                tmp.unlink()
            raise
        return f"sha256:{digest}"

    def get(self, ref: str) -> bytes:
        digest = self._digest(ref)
        try:
            data = self._path(digest).read_bytes()
        except FileNotFoundError:
            raise PublicBlobNotFoundError from None
        if hashlib.sha256(data).hexdigest() != digest:
            raise PublicBlobCorruptError
        return data

    def exists(self, ref: str) -> bool:
        return self._path(self._digest(ref)).is_file()

    @staticmethod
    def _digest(ref: str) -> str:
        match = _REF_RE.match(ref) if isinstance(ref, str) else None
        if match is None:
            raise InvalidPublicRefError
        return match.group(1)

    def _path(self, digest: str) -> Path:
        return self.root / "sha256" / digest[:2] / digest
