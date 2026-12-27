"""Shared keyset pagination helpers (no database). SYNTHETIC data only."""

from __future__ import annotations

import uuid
from datetime import date

import pytest

from app.core.pagination import (
    DateIdCursor,
    InvalidCursorError,
    decode_cursor,
    encode_cursor,
    encode_raw_cursor,
    split_page,
)

ID = uuid.UUID("00000000-0000-4000-8000-000000000001")


def test_cursor_roundtrip() -> None:
    payload = DateIdCursor(d=date(2026, 1, 10), id=ID)
    cursor = encode_cursor(payload)
    assert cursor == encode_raw_cursor(f'{{"d": "2026-01-10", "id": "{ID}"}}')
    assert "=" not in cursor
    assert decode_cursor(cursor, DateIdCursor) == payload


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "not json",
        "null",
        f'{{"d": 20000, "id": "{ID}"}}',  # a number is not a date
        '{"d": "2026-01-10", "id": 5}',
    ],
)
def test_invalid_payload(raw: str) -> None:
    with pytest.raises(InvalidCursorError) as excinfo:
        decode_cursor(encode_raw_cursor(raw), DateIdCursor)
    assert (excinfo.value.status_code, excinfo.value.code) == (422, "invalid_cursor")


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        ([], ([], None)),
        ([1], ([1], None)),
        ([1, 2], ([1, 2], None)),
        ([1, 2, 3], ([1, 2], 2)),
    ],
)
def test_split_page(rows: list[int], expected: tuple[list[int], int | None]) -> None:
    assert split_page(rows, 2) == expected
