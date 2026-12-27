"""CSV import of instrument end-of-day prices (manual, vetted feed; blueprint 5.2). Pure.

Layout (comma-delimited, ``.`` decimals, ISO ``YYYY-MM-DD`` dates)::

    date,instrument,currency,close,adjusted_close,source
    2026-01-02,ISIN:US0000000001,USD,101.25,100.90,SYNTHETIC-EOD

* ``instrument`` is ``NAMESPACE:IDENTIFIER`` with namespace ``ISIN``, ``IBKR_CONID`` or
  ``ticker_exchange`` (``ticker_exchange:SYMBOL:EXCHANGE``). Identifiers are resolved to
  registered instruments by :mod:`app.market_data.price_store`; a price import never creates
  instruments.
* ``close`` (unadjusted) is required and must be positive; ``adjusted_close`` is optional
  (stored, never used to value holdings). ``source`` is optional per row; the form-level
  default fills blank cells, and a row without any source is an error.

Lines starting with ``#`` before the header are comments. Row errors are collected with their
CSV record number and the caller rejects the whole file. Identical duplicate rows collapse;
the same ``(instrument, date, source)`` with different values is ``conflicting_duplicate``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Final, Literal, cast

from app.core.money import to_storage_rate
from app.ingestion.errors import FileErrorCode, ImportFileError
from app.ingestion.parsing import clean_text, parse_currency, parse_date_text, parse_decimal_text
from app.ingestion.profiles import NumberFormat
from app.market_data.fx_csv import (
    MAX_SOURCE_LENGTH,
    FxRowError,
    _decode,
    _is_blank,
    _records,
    _RowParser,
)

PriceNamespace = Literal["ISIN", "IBKR_CONID", "ticker_exchange"]
NAMESPACES: Final[dict[str, PriceNamespace]] = {
    "isin": "ISIN",
    "ibkr_conid": "IBKR_CONID",
    "conid": "IBKR_CONID",
    "ticker_exchange": "ticker_exchange",
}
_REQUIRED: Final = ("date", "instrument", "currency", "close")
_OPTIONAL: Final = ("adjusted_close", "source")
_NUMBERS: Final = NumberFormat(decimal_separator=".")
_DATE_FORMATS: Final = ("%Y-%m-%d",)

PriceRowError = FxRowError


@dataclass(frozen=True, slots=True)
class InstrumentKey:
    namespace: PriceNamespace
    identifier: str

    def __str__(self) -> str:
        return f"{self.namespace}:{self.identifier}"


@dataclass(frozen=True, slots=True)
class PriceImportRow:
    row_number: int
    instrument: InstrumentKey
    price_date: date
    currency: str
    close: Decimal
    adjusted_close: Decimal | None
    source: str

    @property
    def key(self) -> tuple[InstrumentKey, date, str]:
        return (self.instrument, self.price_date, self.source)

    @property
    def values(self) -> tuple[str, Decimal, Decimal | None]:
        return (self.currency, self.close, self.adjusted_close)


@dataclass(slots=True)
class PriceCsvParseResult:
    rows: list[PriceImportRow] = field(default_factory=list)
    errors: list[PriceRowError] = field(default_factory=list)
    records_read: int = 0
    duplicates_collapsed: int = 0


def parse_instrument_key(raw: str) -> InstrumentKey:
    namespace, sep, identifier = raw.strip().partition(":")
    ns = NAMESPACES.get(namespace.strip().casefold())
    identifier = identifier.strip()
    if not sep or ns is None or not identifier or len(identifier) > 64:
        raise ValueError("invalid_instrument")
    if ns == "ISIN":
        identifier = identifier.upper()
    if ns == "ticker_exchange":
        symbol, colon, exchange = identifier.partition(":")
        if not colon or not symbol.strip() or not exchange.strip():
            raise ValueError("invalid_instrument")
        identifier = f"{symbol.strip().upper()}:{exchange.strip().upper()}"
    return InstrumentKey(ns, identifier)


def _price(raw: str) -> Decimal:
    return to_storage_rate(parse_decimal_text(raw, _NUMBERS))


def _source_text(raw: str) -> str:
    return clean_text(raw, max_length=MAX_SOURCE_LENGTH)


def _header_index(header: list[str]) -> dict[str, int]:
    index: dict[str, int] = {}
    for position, raw in enumerate(header):
        name = raw.strip().lstrip("\ufeff").casefold()
        if name not in _REQUIRED and name not in _OPTIONAL:
            continue
        if name in index:
            raise ImportFileError(FileErrorCode.DUPLICATE_COLUMNS, detail=name)
        index[name] = position
    missing = [name for name in _REQUIRED if name not in index]
    if missing:
        raise ImportFileError(FileErrorCode.MISSING_COLUMNS, detail=", ".join(missing))
    return index


def parse_prices_csv(data: bytes, *, default_source: str | None = None) -> PriceCsvParseResult:
    """Parse and validate. Raises :class:`ImportFileError` when the whole file is unusable."""
    if default_source is not None:
        default_source = clean_text(default_source, max_length=MAX_SOURCE_LENGTH) or None
    records = _records(_decode(data), ",")
    position = 0
    while position < len(records) and (
        _is_blank(records[position][1]) or records[position][1][0].lstrip().startswith("#")
    ):
        position += 1
    if position >= len(records):
        raise ImportFileError(FileErrorCode.MISSING_HEADER)
    header = records[position][1]
    index = _header_index(header)

    result = PriceCsvParseResult()
    seen: dict[tuple[InstrumentKey, date, str], PriceImportRow] = {}
    for number, row in records[position + 1 :]:
        if _is_blank(row):
            continue
        result.records_read += 1
        p = _RowParser(number, row, index)
        if not _is_blank(row[len(header) :]):  # a trailing separator adds only blank cells
            p.fail(None, "extra_cells")
        day = p.parse("date", lambda raw: parse_date_text(raw, _DATE_FORMATS))
        instrument = p.parse("instrument", parse_instrument_key)
        currency = p.parse("currency", parse_currency)
        close = p.parse("close", _price)
        adjusted = p.parse("adjusted_close", _price, required=False)
        source = p.parse("source", _source_text, required=False) or default_source
        if source is None:
            p.fail("source", "missing_source")
        if p.errors:
            result.errors.extend(p.errors)
            continue
        item = PriceImportRow(
            number,
            cast(InstrumentKey, instrument),
            cast(date, day),
            cast(str, currency),
            cast(Decimal, close),
            adjusted,
            cast(str, source),
        )
        previous = seen.get(item.key)
        if previous is None:
            seen[item.key] = item
            result.rows.append(item)
        elif previous.values == item.values:
            result.duplicates_collapsed += 1
        else:
            result.errors.append(PriceRowError(number, "close", "conflicting_duplicate"))
    return result
