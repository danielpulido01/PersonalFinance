from __future__ import annotations

from app.auth.passwords import hash_password, needs_rehash, verify_password


def test_hash_is_argon2id_and_verifies() -> None:
    hashed = hash_password("synthetic-passphrase-1")
    assert hashed.startswith("$argon2id$")
    assert "synthetic-passphrase-1" not in hashed
    assert verify_password(hashed, "synthetic-passphrase-1")
    assert not verify_password(hashed, "synthetic-passphrase-2")
    assert not needs_rehash(hashed)


def test_hashes_are_salted() -> None:
    assert hash_password("same-password-xyz") != hash_password("same-password-xyz")


def test_missing_or_malformed_hash_never_verifies() -> None:
    assert not verify_password(None, "anything-at-all")
    assert not verify_password("not-a-hash", "anything-at-all")
    assert not verify_password(None, "wi-dummy-password-for-timing-equalization")
