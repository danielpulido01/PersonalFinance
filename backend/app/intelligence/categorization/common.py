"""Small helpers shared by the categorization modules."""

from __future__ import annotations

from datetime import UTC, datetime

from app.core.errors import AppError


def _err(code: str, message: str, *, status: int = 422, field: str | None = None) -> AppError:
    return AppError(code, message, status_code=status, field=field)


def _now() -> datetime:
    return datetime.now(UTC)
