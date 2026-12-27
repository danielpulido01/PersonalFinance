"""Keyset pagination: opaque cursors, page trimming and the response shape.

A cursor is unpadded base64url. Clients may hold one from before an upgrade, so its content
must stay readable. A list route selects ``limit + 1`` rows and lets :func:`split_page` tell
whether there is a next page.
"""

from __future__ import annotations

import base64
import json
import uuid
from collections.abc import Sequence
from datetime import date

from pydantic import BaseModel, Field

from app.core.errors import AppError


class InvalidCursorError(AppError):
    def __init__(self) -> None:
        super().__init__(
            "invalid_cursor", "The pagination cursor is invalid.", status_code=422, field="cursor"
        )


class DateIdCursor(BaseModel):
    """Position in a list ordered by date, then id."""

    d: date
    id: uuid.UUID


class Page[T](BaseModel):
    items: list[T]
    next_cursor: str | None = Field(description="Opaque; pass as `cursor` for the next page.")


def encode_raw_cursor(raw: str) -> str:
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_raw_cursor(cursor: str) -> str:
    try:
        return base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
    except ValueError:  # includes binascii.Error and UnicodeDecodeError
        raise InvalidCursorError from None


def encode_cursor(payload: BaseModel) -> str:
    return encode_raw_cursor(json.dumps(payload.model_dump(mode="json")))


def decode_cursor[T: BaseModel](cursor: str, model: type[T]) -> T:
    """The payload of ``cursor``; :class:`InvalidCursorError` if it is not a valid ``model``."""
    raw = decode_raw_cursor(cursor)
    try:
        # Strict: a number is not read as a date.
        return model.model_validate_json(raw, strict=True)
    except ValueError:  # includes pydantic.ValidationError
        raise InvalidCursorError from None


def split_page[T](rows: Sequence[T], limit: int) -> tuple[list[T], T | None]:
    """Trim ``limit + 1`` fetched rows to the page.

    Also returns the page's last row if more rows follow (the next cursor points at it),
    else ``None``.
    """
    page = list(rows[:limit])
    return page, page[-1] if page and len(rows) > limit else None
