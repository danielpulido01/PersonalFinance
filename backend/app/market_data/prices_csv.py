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
from app.market_data.csv_feed import MAX_SOURCE_LENGTH, read_feed, text_parser
from app.tabular.parsing import (
    NumberFormat,
    clean_text,
    parse_currency,
    parse_date_text,
    parse_decimal_text,
)
from app.tabular.reader import RowIssue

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
    errors: list[RowIssue] = field(default_factory=list)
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


def _header_name(raw: str) -> str:
    return raw.strip().lstrip("\ufeff").casefold()


def parse_prices_csv(data: bytes, *, default_source: str | None = None) -> PriceCsvParseResult:
    """Parse and validate. Raises :class:`ImportFileError` when the whole file is unusable."""
    if default_source is not None:
        default_source = clean_text(default_source, max_length=MAX_SOURCE_LENGTH) or None
    result = PriceCsvParseResult()
    seen: dict[tuple[InstrumentKey, date, str], PriceImportRow] = {}
    readers = read_feed(
        data, delimiter=",", header_name=_header_name, required=_REQUIRED, optional=_OPTIONAL
    )
    for p in readers:
        result.records_read += 1
        day = p.parse("date", lambda raw: parse_date_text(raw, _DATE_FORMATS))
        instrument = p.parse("instrument", parse_instrument_key)
        currency = p.parse("currency", parse_currency)
        close = p.parse("close", _price)
        adjusted = p.parse("adjusted_close", _price, required=False)
        source = p.parse("source", text_parser(MAX_SOURCE_LENGTH), required=False) or default_source
        if source is None:
            p.fail("source", "missing_source")
        if p.errors:
            result.errors.extend(p.errors)
            continue
        item = PriceImportRow(
            p.number,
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
            result.errors.append(RowIssue(p.number, "close", "conflicting_duplicate"))
    return result
