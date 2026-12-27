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

import csv
import io
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Final

from app.core.money import MoneyError, to_storage_rate
from app.ingestion.errors import CellError, FileErrorCode, ImportFileError
from app.ingestion.file_validation import check_signature
from app.ingestion.parsing import (
    clean_text,
    parse_currency,
    parse_date_text,
    parse_decimal_text,
)
from app.ingestion.profiles import NumberFormat
from app.ingestion.tabular import MAX_CELL_CHARS, MAX_COLUMNS, MAX_DATA_ROWS
from app.market_data.fx import USD_CRC, CurrencyPair
from app.market_data.models import PriceKind

MAX_SOURCE_LENGTH: Final = 64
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


@dataclass(frozen=True, slots=True)
class FxRowError:
    row: int
    column: str | None
    code: str


@dataclass(slots=True)
class FxCsvParseResult:
    rows: list[FxImportRow] = field(default_factory=list)
    errors: list[FxRowError] = field(default_factory=list)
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


def _normalize_header(raw: str) -> str:
    text = unicodedata.normalize("NFKD", raw.strip().lstrip("\ufeff"))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return " ".join(text.casefold().split())


def _decode(data: bytes) -> str:
    check_signature(data, "csv")
    try:
        return data.decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError as exc:
        raise ImportFileError(FileErrorCode.INVALID_ENCODING) from exc


def _records(text: str, delimiter: str) -> list[tuple[int, list[str]]]:
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
    out: list[tuple[int, list[str]]] = []
    try:
        for number, row in enumerate(reader, start=1):
            if number > MAX_DATA_ROWS:
                raise ImportFileError(FileErrorCode.TOO_MANY_ROWS)
            if len(row) > MAX_COLUMNS:
                raise ImportFileError(FileErrorCode.TOO_MANY_COLUMNS)
            if any(len(value) > MAX_CELL_CHARS for value in row):
                raise ImportFileError(FileErrorCode.CELL_TOO_LARGE)
            out.append((number, row))
    except csv.Error as exc:
        raise ImportFileError(FileErrorCode.MALFORMED_CSV) from exc
    return out


def _is_blank(row: list[str]) -> bool:
    return all(not cell.strip() for cell in row)


def _header_index(header: list[str], spec: _LayoutSpec) -> dict[str, int]:
    index: dict[str, int] = {}
    known = set(spec.required) | set(spec.optional)
    for position, raw in enumerate(header):
        name = _normalize_header(raw)
        name = spec.aliases.get(name, name)
        if name not in known:
            continue  # extra columns are ignored
        if name in index:
            raise ImportFileError(FileErrorCode.DUPLICATE_COLUMNS, detail=name)
        index[name] = position
    missing = [name for name in spec.required if name not in index]
    if missing:
        raise ImportFileError(FileErrorCode.MISSING_COLUMNS, detail=", ".join(missing))
    return index


class _RowParser:
    def __init__(self, number: int, row: list[str], index: dict[str, int]) -> None:
        self.number = number
        self.row = row
        self.index = index
        self.errors: list[FxRowError] = []

    def cell(self, name: str) -> str | None:
        position = self.index.get(name)
        if position is None or position >= len(self.row):
            return None
        value = self.row[position].strip()
        return value or None

    def fail(self, column: str | None, code: str) -> None:
        self.errors.append(FxRowError(self.number, column, code))

    def parse[T](self, name: str, parser: Callable[[str], T], *, required: bool = True) -> T | None:
        raw = self.cell(name)
        if raw is None:
            if required:
                self.fail(name, "missing_value")
            return None
        try:
            return parser(raw)
        except CellError as exc:
            self.fail(name, exc.code.value)
        except MoneyError as exc:
            self.fail(name, str(exc))
        except ValueError as exc:
            self.fail(name, str(exc) or "invalid_value")
        return None


def _rate_parser(fmt: NumberFormat) -> Callable[[str], Decimal]:
    def parse(raw: str) -> Decimal:
        return to_storage_rate(parse_decimal_text(raw, fmt))

    return parse


def _kind(raw: str) -> PriceKind:
    try:
        return PriceKind(raw.strip().casefold())
    except ValueError:
        raise ValueError("invalid_kind") from None


def _text_parser(max_length: int) -> Callable[[str], str]:
    def parse(raw: str) -> str:
        return clean_text(raw, max_length=max_length)

    return parse


def _attribution(
    p: _RowParser, default_source: str | None, default_source_uri: str | None
) -> tuple[str | None, str | None]:
    source = p.parse("source", _text_parser(MAX_SOURCE_LENGTH), required=False) or default_source
    uri = (
        p.parse("source_uri", _text_parser(MAX_SOURCE_URI_LENGTH), required=False)
        or default_source_uri
    )
    if source is None:
        p.fail("source", "missing_source")
    return source, uri


def _parse_long(
    p: _RowParser,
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
    p: _RowParser,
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
    records = _records(_decode(data), spec.delimiter)
    position = 0
    while position < len(records) and (
        _is_blank(records[position][1]) or records[position][1][0].lstrip().startswith("#")
    ):
        position += 1
    if position >= len(records):
        raise ImportFileError(FileErrorCode.MISSING_HEADER)
    header = records[position][1]
    index = _header_index(header, spec)
    handler = _parse_long if layout is FxCsvLayout.LONG else _parse_bccr

    result = FxCsvParseResult()
    seen: dict[tuple[CurrencyPair, date, PriceKind, str], FxImportRow] = {}
    for number, row in records[position + 1 :]:
        if _is_blank(row):
            continue
        result.records_read += 1
        parser = _RowParser(number, row, index)
        if not _is_blank(row[len(header) :]):  # a trailing separator adds only blank cells
            parser.fail(None, "extra_cells")
        rows = handler(parser, spec, default_source, default_source_uri)
        if parser.errors:
            result.errors.extend(parser.errors)
            continue
        for item in rows:
            previous = seen.get(item.key)
            if previous is None:
                seen[item.key] = item
                result.rows.append(item)
            elif previous.rate == item.rate:
                result.duplicates_collapsed += 1
            else:
                result.errors.append(FxRowError(number, "rate", "conflicting_duplicate"))
    return result
