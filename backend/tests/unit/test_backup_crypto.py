"""Chunked AES-GCM backup stream: round trips and every tampering mode fails (synthetic bytes)."""

from __future__ import annotations

import io

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.backup.crypto import HEADER_BYTES, TAG_BYTES, EncryptingWriter, decrypt_stream
from app.backup.errors import BackupDecryptionError, BackupKeyInvalidError

KEY = bytes(range(32))
OTHER = bytes(reversed(range(32)))
CHUNK = 64


def _encrypt(data: bytes, key: bytes = KEY, chunk: int = CHUNK) -> bytes:
    sink = io.BytesIO()
    writer = EncryptingWriter(sink, key, chunk_size=chunk)
    for i in range(0, len(data), 7):  # many small writes
        writer.write(data[i : i + 7])
    writer.close()
    return sink.getvalue()


def _decrypt(blob: bytes, key: bytes = KEY) -> bytes:
    out = io.BytesIO()
    decrypt_stream(io.BytesIO(blob), out, key)
    return out.getvalue()


@pytest.mark.parametrize("size", [0, 1, CHUNK - 1, CHUNK, CHUNK + 1, 3 * CHUNK, 3 * CHUNK + 5])
def test_round_trip_sizes(size: int) -> None:
    data = bytes(i % 251 for i in range(size))
    sealed = _encrypt(data)
    assert _decrypt(sealed) == data
    chunks = max(1, -(-size // CHUNK))
    assert len(sealed) == HEADER_BYTES + size + chunks * TAG_BYTES


@settings(max_examples=50, deadline=None)
@given(st.binary(max_size=600))
def test_round_trip_property(data: bytes) -> None:
    assert _decrypt(_encrypt(data)) == data


def test_fresh_nonce_per_archive() -> None:
    assert _encrypt(b"same synthetic bytes") != _encrypt(b"same synthetic bytes")


def test_wrong_key_fails() -> None:
    with pytest.raises(BackupDecryptionError):
        _decrypt(_encrypt(b"synthetic" * 30), OTHER)


@pytest.mark.parametrize("position", [0, 5, HEADER_BYTES + 3, -1])
def test_any_flipped_byte_fails(position: int) -> None:
    sealed = bytearray(_encrypt(b"synthetic" * 30))
    sealed[position] ^= 0x40
    with pytest.raises(BackupDecryptionError):
        _decrypt(bytes(sealed))


def test_truncation_at_chunk_boundary_fails() -> None:
    sealed = _encrypt(bytes(3 * CHUNK + 10))
    boundary = HEADER_BYTES + 2 * (CHUNK + TAG_BYTES)
    with pytest.raises(BackupDecryptionError):
        _decrypt(sealed[:boundary])


def test_truncated_or_appended_or_reordered_fails() -> None:
    sealed = _encrypt(bytes(3 * CHUNK + 10))
    size = CHUNK + TAG_BYTES
    c0 = sealed[HEADER_BYTES : HEADER_BYTES + size]
    c1 = sealed[HEADER_BYTES + size : HEADER_BYTES + 2 * size]
    swapped = sealed[:HEADER_BYTES] + c1 + c0 + sealed[HEADER_BYTES + 2 * size :]
    for bad in (sealed[:-1], sealed + b"\x00", swapped, sealed[: HEADER_BYTES - 1], b""):
        with pytest.raises(BackupDecryptionError):
            _decrypt(bad)


def test_key_length_is_checked() -> None:
    with pytest.raises(BackupKeyInvalidError):
        EncryptingWriter(io.BytesIO(), b"short")
