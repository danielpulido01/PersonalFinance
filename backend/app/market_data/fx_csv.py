"""CSV import of FX observations (manual, vetted feed; blueprint 5.2). Pure: bytes -> rows.

Two explicit layouts (no guessing; the caller names the layout):

``long`` (canonical, comma-delimited, ``.`` decimals, ISO ``YYYY-MM-DD`` dates)::

    date,base_currency,quote_currency,kind,rate,source,source_uri
    2026-01-02,USD,CRC,reference,505.25,SYNTHETIC-BCCR,

  ``source``/``source_uri`` columns are optional; the form-level default fills blank cells.

``bccr`` (shaped like a BCCR USD/CRC buy/sell export: ``;``-delimited, ``,`` decimals,
``DD/MM/YYYY`` dates; header ``Fecha;Tipo de cambio de compra;Tipo de cambio de venta``, the
short forms ``compra``/``venta`` are accepted too). Rows become ``USD/CRC`` ``buy`` and
``sell`` observations; the source attribution comes from the form. A blank buy or sell cell
(no publication that day) produces no observation - it is never read as zero.

Lines starting with ``#`` before the header are comments (synthetic fixtures label
themselves). Every row error is collected with its CSV record number; a file with any row
error must be rejected as a whole by the caller. Duplicate rows with the same value collapse;
the same key with a different value inside one file is a ``conflicting_duplicate`` error.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Final

from app.core.money import to_storage_rate
from app.market_data.csv_feed import MAX_SOURCE_LENGTH, read_feed, text_parser
from app.market_data.fx import USD_CRC, CurrencyPair
from app.market_data.models import PriceKind
from app.tabular.parsing import (
    NumberFormat,
    clean_text,
    parse_currency,
    parse_date_text,
    parse_decimal_text,
)
from app.tabular.reader import RowIssue, RowReader

MAX_SOURCE_URI_LENGTH: Final = 2000


class FxCsvLayout(StrEnum):
    LONG = "long"
    BCCR = "bccr"


@dataclass(frozen=True, slots=True)
class FxImportRow:
    """A validated row ready to store (one observation)."""

    row_number: int
    pair: CurrencyPair
    rate_date: date
    kind: PriceKind
    rate: Decimal
    source: str
    source_uri: str | None = None

    @property
    def key(self) -> tuple[CurrencyPair, date, PriceKind, str]:
        return (self.pair, self.rate_date, self.kind, self.source)


@dataclass(slots=True)
class FxCsvParseResult:
    rows: list[FxImportRow] = field(default_factory=list)
    errors: list[RowIssue] = field(default_factory=list)
    records_read: int = 0
    duplicates_collapsed: int = 0


@dataclass(frozen=True, slots=True)
class _LayoutSpec:
    delimiter: str
    number_format: NumberFormat
    date_formats: tuple[str, ...]
    required: tuple[str, ...]
    optional: tuple[str, ...]
    aliases: dict[str, str]


_LAYOUTS: Final[dict[FxCsvLayout, _LayoutSpec]] = {
    FxCsvLayout.LONG: _LayoutSpec(
        delimiter=",",
        number_format=NumberFormat(decimal_separator="."),
        date_formats=("%Y-%m-%d",),
        required=("date", "base_currency", "quote_currency", "kind", "rate"),
        optional=("source", "source_uri"),
        aliases={},
    ),
    FxCsvLayout.BCCR: _LayoutSpec(
        delimiter=";",
        number_format=NumberFormat(decimal_separator=","),
        date_formats=("%d/%m/%Y",),
        required=("fecha", "compra", "venta"),
        optional=(),
        aliases={"tipo de cambio de compra": "compra", "tipo de cambio de venta": "venta"},
    ),
}


def _header_name(raw: str, aliases: dict[str, str]) -> str:
    """Accents, case and repeated spaces are ignored; aliases map to the canonical name."""
    text = unicodedata.normalize("NFKD", raw.strip().lstrip("\ufeff"))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    name = " ".join(text.casefold().split())
    return aliases.get(name, name)


def _rate_parser(fmt: NumberFormat) -> Callable[[str], Decimal]:
    def parse(raw: str) -> Decimal:
        return to_storage_rate(parse_decimal_text(raw, fmt))

    return parse


def _kind(raw: str) -> PriceKind:
    try:
        return PriceKind(raw.strip().casefold())
    except ValueError:
        raise ValueError("invalid_kind") from None


def _attribution(
    p: RowReader[str], default_source: str | None, default_source_uri: str | None
) -> tuple[str | None, str | None]:
    source = p.parse("source", text_parser(MAX_SOURCE_LENGTH), required=False) or default_source
    uri = (
        p.parse("source_uri", text_parser(MAX_SOURCE_URI_LENGTH), required=False)
        or default_source_uri
    )
    if source is None:
        p.fail("source", "missing_source")
    return source, uri


def _parse_long(
    p: RowReader[str],
    spec: _LayoutSpec,
    default_source: str | None,
    default_source_uri: str | None,
) -> list[FxImportRow]:
    day = p.parse("date", lambda raw: parse_date_text(raw, spec.date_formats))
    base = p.parse("base_currency", parse_currency)
    quote = p.parse("quote_currency", parse_currency)
    kind = p.parse("kind", _kind)
    rate = p.parse("rate", _rate_parser(spec.number_format))
    source, uri = _attribution(p, default_source, default_source_uri)
    if base is not None and quote is not None and base == quote:
        p.fail("quote_currency", "same_currency_pair")
        return []
    if day is None or base is None or quote is None or kind is None or rate is None:
        return []
    if source is None:
        return []
    return [FxImportRow(p.number, CurrencyPair(base, quote), day, kind, rate, source, uri)]


def _parse_bccr(
    p: RowReader[str],
    spec: _LayoutSpec,
    default_source: str | None,
    default_source_uri: str | None,
) -> list[FxImportRow]:
    day = p.parse("fecha", lambda raw: parse_date_text(raw, spec.date_formats))
    parse_rate = _rate_parser(spec.number_format)
    buy = p.parse("compra", parse_rate, required=False)
    sell = p.parse("venta", parse_rate, required=False)
    if default_source is None:
        p.fail("source", "missing_source")
        return []
    if day is None or p.errors:
        return []
    out = []
    for kind, rate in ((PriceKind.BUY, buy), (PriceKind.SELL, sell)):
        if rate is not None:
            out.append(
                FxImportRow(p.number, USD_CRC, day, kind, rate, default_source, default_source_uri)
            )
    return out


def parse_fx_csv(
    data: bytes,
    *,
    layout: FxCsvLayout = FxCsvLayout.LONG,
    default_source: str | None = None,
    default_source_uri: str | None = None,
) -> FxCsvParseResult:
    """Parse and validate. Raises :class:`ImportFileError` when the whole file is unusable."""
    spec = _LAYOUTS[layout]
    if default_source is not None:
        default_source = clean_text(default_source, max_length=MAX_SOURCE_LENGTH) or None
    if default_source_uri is not None:
        default_source_uri = (
            clean_text(default_source_uri, max_length=MAX_SOURCE_URI_LENGTH) or None
        )
    handler = _parse_long if layout is FxCsvLayout.LONG else _parse_bccr

    result = FxCsvParseResult()
    seen: dict[tuple[CurrencyPair, date, PriceKind, str], FxImportRow] = {}
    readers = read_feed(
        data,
        delimiter=spec.delimiter,
        header_name=lambda raw: _header_name(raw, spec.aliases),
        required=spec.required,
        optional=spec.optional,
    )
    for reader in readers:
        result.records_read += 1
        rows = handler(reader, spec, default_source, default_source_uri)
        if reader.errors:
            result.errors.extend(reader.errors)
            continue
        for item in rows:
            previous = seen.get(item.key)
            if previous is None:
                seen[item.key] = item
                result.rows.append(item)
            elif previous.rate == item.rate:
                result.duplicates_collapsed += 1
            else:
                result.errors.append(RowIssue(reader.number, "rate", "conflicting_duplicate"))
    return result
