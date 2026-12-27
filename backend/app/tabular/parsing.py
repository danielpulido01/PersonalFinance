"""Strict, locale-aware cell parsers shared by every importer.

Rules (blueprint section 4, step 3): numbers are normalized to a plain ``-1234.56`` string by
the profile's explicit separators and then parsed with ``Decimal(str)``; dates are parsed only
with the profile's explicit formats. Anything that does not match exactly raises
:class:`~app.tabular.errors.CellError` - there is no guessing and no silent coercion.
"""

from __future__ import annotations

import functools
import re
import unicodedata
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, model_validator

from app.core.money import SUPPORTED_CURRENCIES, MoneyError, to_storage_money
from app.tabular.errors import CellError, RowErrorCode

MIN_DATE = date(1900, 1, 1)
MAX_DATE = date(2100, 12, 31)
MAX_TEXT_LENGTH = 1000
MAX_NUMBER_LENGTH = 64

_WHITESPACE = " \t\r\n\u00a0\u202f\u2007"
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")

DecimalSeparator = Literal[".", ","]
ThousandsSeparator = Literal[",", ".", " ", "'", "\u00a0", "\u202f"]


class NumberFormat(BaseModel):
    """Locale number format. ``thousands_separator=None`` means no grouping is accepted."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    decimal_separator: DecimalSeparator
    thousands_separator: ThousandsSeparator | None = None
    parentheses_negative: bool = False
    #: Literal currency symbols/codes allowed directly around the number (e.g. "₡", "$").
    currency_symbols: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _separators_differ(self) -> Self:
        if self.thousands_separator == self.decimal_separator:
            raise ValueError("decimal and thousands separators must differ")
        for symbol in self.currency_symbols:
            if not symbol or any(ch.isdigit() or ch in ".,-+()" for ch in symbol):
                raise ValueError("currency symbols must be non-empty and contain no digits/signs")
        return self


@functools.lru_cache(maxsize=64)
def _grouped_pattern(decimal_sep: str, thousands_sep: str | None) -> re.Pattern[str]:
    d = re.escape(decimal_sep)
    plain = rf"\d+(?:{d}\d+)?"
    if thousands_sep is None:
        return re.compile(rf"^{plain}$", re.ASCII)
    t = re.escape(thousands_sep)
    grouped = rf"\d{{1,3}}(?:{t}\d{{3}})+(?:{d}\d+)?"
    return re.compile(rf"^(?:{grouped}|{plain})$", re.ASCII)


def strip_text(raw: str) -> str:
    return raw.strip(_WHITESPACE)


def parse_decimal_text(raw: str, fmt: NumberFormat) -> Decimal:
    """Parse a locale-formatted number exactly. Raises ``CellError`` (``invalid_decimal``).

    Accepted shape: optional sign (``-``/``+``) or, if the profile allows it, surrounding
    parentheses for negatives; optional currency symbol from the profile; digits with the
    profile's decimal separator and optional *correctly grouped* thousands separators.
    """
    text = strip_text(raw)
    if not text or len(text) > MAX_NUMBER_LENGTH:
        raise CellError(RowErrorCode.INVALID_DECIMAL)
    negative = False
    if text.startswith("(") and text.endswith(")"):
        if not fmt.parentheses_negative:
            raise CellError(RowErrorCode.INVALID_DECIMAL)
        negative = True
        text = strip_text(text[1:-1])
    if text[:1] in "-+":
        if negative:  # "(-5)" is contradictory
            raise CellError(RowErrorCode.INVALID_DECIMAL)
        negative = text[0] == "-"
        text = strip_text(text[1:])
    for symbol in fmt.currency_symbols:
        if text.startswith(symbol):
            text = strip_text(text[len(symbol) :])
            break
        if text.endswith(symbol):
            text = strip_text(text[: -len(symbol)])
            break
    if not _grouped_pattern(fmt.decimal_separator, fmt.thousands_separator).fullmatch(text):
        raise CellError(RowErrorCode.INVALID_DECIMAL)
    if fmt.thousands_separator is not None:
        text = text.replace(fmt.thousands_separator, "")
    if fmt.decimal_separator != ".":
        text = text.replace(fmt.decimal_separator, ".")
    try:
        value = Decimal(("-" if negative else "") + text)
    except InvalidOperation as exc:  # pragma: no cover - the regex already guarantees shape
        raise CellError(RowErrorCode.INVALID_DECIMAL) from exc
    return value


def decimal_from_number(raw: int | float | Decimal) -> Decimal:
    """Exact Decimal from a spreadsheet numeric cell.

    Spreadsheet numbers are IEEE doubles; ``Decimal(str(raw))`` uses the shortest decimal that
    round-trips, which is what the spreadsheet displays (``1234.56``, not
    ``1234.55999999999994543031789362430572509765625``).
    """
    if isinstance(raw, bool):
        raise CellError(RowErrorCode.UNEXPECTED_CELL_TYPE)
    if isinstance(raw, float) and (raw != raw or raw in (float("inf"), float("-inf"))):
        raise CellError(RowErrorCode.INVALID_DECIMAL)
    try:
        return Decimal(str(raw))
    except InvalidOperation as exc:  # pragma: no cover - str() of a finite number is valid
        raise CellError(RowErrorCode.INVALID_DECIMAL) from exc


def check_money(value: Decimal) -> Decimal:
    """Exact fit into ``NUMERIC(24,8)``; never rounds."""
    try:
        return to_storage_money(value)
    except MoneyError as exc:
        code = (
            RowErrorCode.TOO_MANY_DECIMAL_PLACES
            if str(exc) == "too_many_decimal_places"
            else RowErrorCode.DECIMAL_OUT_OF_RANGE
        )
        raise CellError(code) from exc


def _check_range(value: date) -> date:
    if not MIN_DATE <= value <= MAX_DATE:
        raise CellError(RowErrorCode.DATE_OUT_OF_RANGE)
    return value


def parse_date_text(raw: str, formats: tuple[str, ...]) -> date:
    """Parse with every profile format; exactly one distinct result is required.

    ``invalid_date`` if no format matches; ``ambiguous_date`` if two formats give different
    dates (e.g. ``03/04/2026`` under both ``%d/%m/%Y`` and ``%m/%d/%Y``).
    """
    text = strip_text(raw)
    if not text or len(text) > 40:
        raise CellError(RowErrorCode.INVALID_DATE)
    results: set[date] = set()
    for fmt in formats:
        try:
            results.add(datetime.strptime(text, fmt).date())  # noqa: DTZ007 - date only
        except ValueError:
            continue
    if not results:
        raise CellError(RowErrorCode.INVALID_DATE)
    if len(results) > 1:
        raise CellError(RowErrorCode.AMBIGUOUS_DATE)
    return _check_range(results.pop())


def date_from_cell(raw: date | datetime) -> date:
    """A native spreadsheet date cell (no timezone: it is the statement's local date)."""
    return _check_range(raw.date() if isinstance(raw, datetime) else raw)


def clean_text(raw: str, *, max_length: int = MAX_TEXT_LENGTH) -> str:
    """Trim outer whitespace; reject control characters and over-long values."""
    text = strip_text(raw)
    if len(text) > max_length:
        raise CellError(RowErrorCode.VALUE_TOO_LONG)
    if any(unicodedata.category(ch) == "Cc" for ch in text):
        raise CellError(RowErrorCode.CONTROL_CHARACTERS)
    return text


def parse_currency(raw: str) -> str:
    """ISO code exactly as written (upper-case, trimmed); must be a supported currency."""
    text = strip_text(raw)
    if not _CURRENCY_RE.fullmatch(text):
        raise CellError(RowErrorCode.INVALID_CURRENCY)
    if text not in SUPPORTED_CURRENCIES:
        raise CellError(RowErrorCode.UNSUPPORTED_CURRENCY)
    return text


def normalize_description(text: str) -> str:
    """Canonical form for matching/fingerprints: NFKC, case-folded, single spaces."""
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())
