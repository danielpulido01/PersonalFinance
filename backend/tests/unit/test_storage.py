"""Encrypted blob storage: round trip, nonce freshness, AAD binding, key handling.

All payloads are synthetic bytes.
"""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

import pytest
from pydantic import SecretStr

from app.core.config import Settings
from app.core.storage import (
    MAGIC,
    NONCE_BYTES,
    BlobDecryptionError,
    BlobKeyInvalidError,
    BlobKeyLocationError,
    BlobKeyMissingError,
    BlobNotFoundError,
    BlobStore,
    InvalidBlobIdError,
    StorageError,
    blob_path,
    decode_key,
    generate_key,
    iter_blobs,
    load_blob_key,
    open_blob_store,
    write_key_file,
)
from tests.support.api import make_settings

PAYLOAD = b"date,description,amount\n2026-01-02,SYNTHETIC COFFEE,-3.50\n"


def _settings(tmp_path: Path, **kw: object) -> Settings:
    return make_settings(blob_dir=tmp_path / "blobs", **kw)


@pytest.fixture
def store(tmp_path: Path) -> BlobStore:
    return BlobStore(tmp_path / "blobs", decode_key(generate_key()))


def _blob_file(store: BlobStore, blob_id: str) -> Path:
    return store.root / blob_id[:2] / blob_id


def test_round_trip_and_ciphertext_hides_plaintext(store: BlobStore) -> None:
    blob_id = store.put(PAYLOAD)
    assert store.get(blob_id) == PAYLOAD
    raw = _blob_file(store, blob_id).read_bytes()
    assert raw.startswith(MAGIC)
    assert b"SYNTHETIC" not in raw
    assert len(raw) == len(MAGIC) + NONCE_BYTES + len(PAYLOAD) + 16


def test_empty_payload_round_trips(store: BlobStore) -> None:
    assert store.get(store.put(b"")) == b""


def test_fresh_nonce_and_opaque_id_per_blob(store: BlobStore) -> None:
    ids = [store.put(PAYLOAD) for _ in range(20)]
    assert len(set(ids)) == 20
    assert all(len(i) == 32 and all(c in "0123456789abcdef" for c in i) for i in ids)
    nonces = {_blob_file(store, i).read_bytes()[4 : 4 + NONCE_BYTES] for i in ids}
    assert len(nonces) == 20
    ciphertexts = {_blob_file(store, i).read_bytes()[4 + NONCE_BYTES :] for i in ids}
    assert len(ciphertexts) == 20


def test_no_original_names_on_disk(store: BlobStore) -> None:
    store.put(PAYLOAD)
    names = [p.name for p in store.root.rglob("*")]
    assert all(len(n) in (2, 32) for n in names), names
    assert not any(n.endswith(".tmp") for n in names)


def test_wrong_key_fails_safely(store: BlobStore) -> None:
    blob_id = store.put(PAYLOAD)
    other = BlobStore(store.root, decode_key(generate_key()))
    with pytest.raises(BlobDecryptionError) as excinfo:
        other.get(blob_id)
    assert str(excinfo.value) == "blob_decryption_failed"


def test_tampering_is_detected(store: BlobStore) -> None:
    blob_id = store.put(PAYLOAD)
    path = _blob_file(store, blob_id)
    data = bytearray(path.read_bytes())
    data[-1] ^= 0x01
    path.write_bytes(bytes(data))
    with pytest.raises(BlobDecryptionError):
        store.get(blob_id)


def test_truncated_or_foreign_file_is_rejected(store: BlobStore) -> None:
    blob_id = store.put(PAYLOAD)
    path = _blob_file(store, blob_id)
    path.write_bytes(path.read_bytes()[:10])
    with pytest.raises(BlobDecryptionError):
        store.get(blob_id)
    path.write_bytes(b"PLAINTEXT, NOT A BLOB" * 4)
    with pytest.raises(BlobDecryptionError):
        store.get(blob_id)


def test_aad_binds_ciphertext_to_blob_id(store: BlobStore) -> None:
    a, b = store.put(PAYLOAD), store.put(b"other synthetic bytes")
    _blob_file(store, b).write_bytes(_blob_file(store, a).read_bytes())
    with pytest.raises(BlobDecryptionError):
        store.get(b)


@pytest.mark.parametrize(
    "blob_id", ["../etc/passwd", "..", "ABCDEF" * 6, "a" * 31, "a" * 33, "", "a/b" + "0" * 29]
)
def test_invalid_blob_ids_rejected(store: BlobStore, blob_id: str) -> None:
    with pytest.raises(InvalidBlobIdError):
        store.get(blob_id)
    with pytest.raises(InvalidBlobIdError):
        store.delete(blob_id)


def test_blob_layout_is_fixed_and_strays_are_not_listed(store: BlobStore) -> None:
    """Existing blobs must stay findable, so the layout is spelled out here."""
    blob_id = "ab" + "0" * 30
    assert blob_path(store.root, blob_id) == store.root / "ab" / blob_id
    assert list(iter_blobs(store.root)) == []  # the directory does not exist yet
    stored = sorted(store.put(PAYLOAD) for _ in range(3))
    for stray in ("zz/" + blob_id, "cd/" + blob_id, f"ab/.{blob_id}.0000.tmp", "ab/notes", blob_id):
        path = store.root / stray
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"stray")
    assert list(iter_blobs(store.root)) == [(i, _blob_file(store, i)) for i in stored]


def test_missing_blob_and_delete(store: BlobStore) -> None:
    with pytest.raises(BlobNotFoundError):
        store.get("0" * 32)
    blob_id = store.put(PAYLOAD)
    assert store.exists(blob_id)
    assert store.delete(blob_id) is True
    assert store.delete(blob_id) is False
    assert not store.exists(blob_id)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
def test_permissions_are_owner_only(store: BlobStore) -> None:
    blob_id = store.put(PAYLOAD)
    path = _blob_file(store, blob_id)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(store.root.stat().st_mode) == 0o700


# --- key handling ------------------------------------------------------------------------


def test_absent_key_fails_with_typed_error(tmp_path: Path) -> None:
    with pytest.raises(BlobKeyMissingError):
        open_blob_store(_settings(tmp_path))
    with pytest.raises(BlobKeyMissingError):
        load_blob_key(_settings(tmp_path, blob_key_file=tmp_path / "keys" / "missing.key"))


@pytest.mark.parametrize("bad", ["", "not base64 !!", "c2hvcnQ=", generate_key() + "AAAA"])
def test_malformed_key_fails_with_typed_error(tmp_path: Path, bad: str) -> None:
    with pytest.raises(BlobKeyInvalidError):
        load_blob_key(_settings(tmp_path, blob_key=SecretStr(bad)))
    key_file = tmp_path / "keys" / "bad.key"
    key_file.parent.mkdir(exist_ok=True)
    key_file.write_text(bad, encoding="ascii")
    with pytest.raises(BlobKeyInvalidError):
        load_blob_key(_settings(tmp_path, blob_key_file=key_file))


def test_key_file_preferred_and_round_trips(tmp_path: Path) -> None:
    key_file = tmp_path / "keys" / "blob.key"
    write_key_file(key_file)
    settings = _settings(tmp_path, blob_key_file=key_file, blob_key=SecretStr(generate_key()))
    assert load_blob_key(settings) == decode_key(key_file.read_text(encoding="ascii"))
    store = open_blob_store(settings)
    assert store.get(store.put(PAYLOAD)) == PAYLOAD
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(key_file).st_mode) == 0o600
    with pytest.raises(FileExistsError):
        write_key_file(key_file)  # never overwrites an existing key


def test_env_key_works(tmp_path: Path) -> None:
    key = generate_key()
    store = open_blob_store(_settings(tmp_path, blob_key=SecretStr(key)))
    assert store.get(store.put(PAYLOAD)) == PAYLOAD


def test_key_file_inside_blob_dir_is_refused(tmp_path: Path) -> None:
    inside = tmp_path / "blobs" / "blob.key"
    write_key_file(inside)
    with pytest.raises(BlobKeyLocationError):
        load_blob_key(_settings(tmp_path, blob_key_file=inside))


def test_errors_carry_no_secrets_or_paths(tmp_path: Path) -> None:
    key = generate_key()
    for exc_type in (BlobKeyMissingError, BlobKeyInvalidError, BlobDecryptionError):
        err = exc_type()
        assert isinstance(err, StorageError)
        assert str(err) == err.code
        assert key not in str(err) and str(tmp_path) not in str(err)


def test_store_rejects_wrong_length_key(tmp_path: Path) -> None:
    with pytest.raises(BlobKeyInvalidError):
        BlobStore(tmp_path, b"short")
