"""Chunked, streamed AES-256-GCM for backup archives (STREAM construction).

File layout::

    header  = MAGIC "WIBK" || version (1 byte) || chunk_size (4 bytes BE) || nonce_prefix (7)
    chunk_i = AES-GCM(key, nonce = nonce_prefix || i (4 bytes BE) || last (1 byte),
                      plaintext_i, aad = header)

Every chunk but the last holds exactly ``chunk_size`` plaintext bytes; the last one (possibly
empty) is sealed with ``last = 1``. So reordering, dropping, truncating at a chunk boundary or
appending data all fail authentication, as does a wrong key. A fresh random nonce prefix per
archive means one key can safely encrypt many archives.

Decryption writes plaintext out chunk by chunk *as it is authenticated*: callers must treat the
output as untrusted until :func:`decrypt_stream` returns successfully (restore decrypts into a
private temp directory and only uses it afterwards).
"""

from __future__ import annotations

import secrets
import struct
from typing import BinaryIO

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.backup.errors import BackupDecryptionError, BackupKeyInvalidError

MAGIC = b"WIBK"
VERSION = 1
KEY_BYTES = 32
TAG_BYTES = 16
PREFIX_BYTES = 7
DEFAULT_CHUNK_SIZE = 1024 * 1024
MAX_CHUNK_SIZE = 16 * 1024 * 1024
_HEADER = struct.Struct(">4sBI7s")
HEADER_BYTES = _HEADER.size


def _nonce(prefix: bytes, index: int, last: bool) -> bytes:
    if index >= 2**32:
        raise BackupDecryptionError  # pragma: no cover - 4 PiB at 1 MiB chunks
    return prefix + struct.pack(">IB", index, 1 if last else 0)


def _aead(key: bytes) -> AESGCM:
    if len(key) != KEY_BYTES:
        raise BackupKeyInvalidError
    return AESGCM(key)


class EncryptingWriter:
    """A write-only binary file object that encrypts into ``sink``. Call :meth:`close`."""

    def __init__(self, sink: BinaryIO, key: bytes, *, chunk_size: int = DEFAULT_CHUNK_SIZE):
        if not 0 < chunk_size <= MAX_CHUNK_SIZE:
            raise ValueError("chunk_size out of range")
        self._aead = _aead(key)
        self._sink = sink
        self._chunk_size = chunk_size
        self._prefix = secrets.token_bytes(PREFIX_BYTES)
        self._header = _HEADER.pack(MAGIC, VERSION, chunk_size, self._prefix)
        self._buffer = bytearray()
        self._index = 0
        self._closed = False
        sink.write(self._header)

    def write(self, data: bytes | bytearray | memoryview) -> int:
        if self._closed:
            raise ValueError("write to closed EncryptingWriter")
        self._buffer += data
        # Keep at least one byte back so the final chunk is never mistaken for a full one.
        while len(self._buffer) > self._chunk_size:
            self._emit(bytes(self._buffer[: self._chunk_size]), last=False)
            del self._buffer[: self._chunk_size]
        return len(data)

    def _emit(self, plaintext: bytes, *, last: bool) -> None:
        nonce = _nonce(self._prefix, self._index, last)
        self._sink.write(self._aead.encrypt(nonce, plaintext, self._header))
        self._index += 1

    def close(self) -> None:
        if self._closed:
            return
        self._emit(bytes(self._buffer), last=True)
        self._buffer.clear()
        self._closed = True

    def flush(self) -> None:  # file-object protocol (tarfile calls it)
        return None

    def __enter__(self) -> EncryptingWriter:
        return self

    def __exit__(self, *exc: object) -> None:
        if exc[0] is None:
            self.close()


def _read_exact(source: BinaryIO, size: int) -> bytes:
    parts: list[bytes] = []
    remaining = size
    while remaining > 0:
        part = source.read(remaining)
        if not part:
            break
        parts.append(part)
        remaining -= len(part)
    return b"".join(parts)


def decrypt_stream(source: BinaryIO, sink: BinaryIO, key: bytes) -> int:
    """Authenticate and decrypt ``source`` into ``sink``; returns the plaintext byte count.

    Raises :class:`BackupDecryptionError` on a wrong key or any tampering/truncation.
    """
    aead = _aead(key)
    header = _read_exact(source, HEADER_BYTES)
    if len(header) != HEADER_BYTES:
        raise BackupDecryptionError
    magic, version, chunk_size, prefix = _HEADER.unpack(header)
    if magic != MAGIC or version != VERSION or not 0 < chunk_size <= MAX_CHUNK_SIZE:
        raise BackupDecryptionError
    sealed_size = chunk_size + TAG_BYTES
    total = 0
    index = 0
    current = _read_exact(source, sealed_size)
    while True:
        if len(current) < TAG_BYTES:
            raise BackupDecryptionError  # truncated (or no final chunk)
        following = _read_exact(source, sealed_size) if len(current) == sealed_size else b""
        last = not following
        try:
            plaintext = aead.decrypt(_nonce(prefix, index, last), current, header)
        except InvalidTag as exc:
            raise BackupDecryptionError from exc
        sink.write(plaintext)
        total += len(plaintext)
        if last:
            return total
        index += 1
        current = following
