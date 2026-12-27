"""How each CSV importer (bank, FX, prices) reads a file: header matching, limits, error codes.

The three importers share one reading layer but follow different rules on purpose. These tests
state the differences side by side. All data is SYNTHETIC.
"""

from __future__ import annotations

import io
from collections.abc import Callable

import pytest

from app.ingestion.adapters import CsvAdapter
from app.ingestion.errors import FileErrorCode, ImportFileError
from app.ingestion.examples import USD_CARD
from app.ingestion.profiles import ImportProfileRef
from app.market_data.fx_csv import FxCsvLayout, parse_fx_csv
from app.market_data.prices_csv import parse_prices_csv

BANK_HEADER = "Posted Date,Transaction Date,Description,Amount,Currency,Transaction ID"
BANK_ROW = "01/02/2026,01/02/2026,SYNTHETIC SHOP,12.50,USD,T1"
FX_HEADER = "date,base_currency,quote_currency,kind,rate,source"
FX_ROW = "2026-01-02,USD,CRC,mid,500,S"
BCCR_HEADER = "Fecha;compra;venta"
BCCR_ROW = "02/01/2026;500,00;510,00"
PRICE_HEADER = "date,instrument,currency,close,adjusted_close,source"
PRICE_ROW = "2026-01-02,ISIN:US0000000001,USD,10,,S"

Errors = list[tuple[int, str | None, str]]


def bank(data: bytes) -> tuple[int, Errors]:
    profile = ImportProfileRef(name="Synthetic", version=1, configuration=USD_CARD)
    result = CsvAdapter().parse(io.BytesIO(data), profile)
    errors = [(e.row_number, e.column, e.code.value) for e in result.row_errors]
    return len(result.typed_events), errors


def fx(data: bytes) -> tuple[int, Errors]:
    result = parse_fx_csv(data)
    return len(result.rows), [(e.row, e.column, e.code) for e in result.errors]


def bccr(data: bytes) -> tuple[int, Errors]:
    result = parse_fx_csv(data, layout=FxCsvLayout.BCCR, default_source="S")
    return len(result.rows), [(e.row, e.column, e.code) for e in result.errors]


def prices(data: bytes) -> tuple[int, Errors]:
    result = parse_prices_csv(data)
    return len(result.rows), [(e.row, e.column, e.code) for e in result.errors]


Importer = Callable[[bytes], tuple[int, Errors]]
SAMPLES: list[tuple[Importer, str, str, str]] = [
    (bank, ",", BANK_HEADER, BANK_ROW),
    (fx, ",", FX_HEADER, FX_ROW),
    (bccr, ";", BCCR_HEADER, BCCR_ROW),
    (prices, ",", PRICE_HEADER, PRICE_ROW),
]
every_importer = pytest.mark.parametrize(
    ("read", "sep", "header", "row"), SAMPLES, ids=["bank", "fx", "bccr", "prices"]
)


def _rejected(read: Importer, data: bytes) -> tuple[str, str | None]:
    with pytest.raises(ImportFileError) as info:
        read(data)
    return info.value.code.value, info.value.detail


# -- header matching ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("old", "new", "missing"),
    [
        ("Posted Date", " \u00a0Posted Date\t", None),  # only outer whitespace is trimmed
        ("Posted Date", "posted date", "Posted Date"),
        ("Posted Date", "Posted  Date", "Posted Date"),
        ("Posted Date", "Pósted Date", "Posted Date"),
        ("Posted Date", "\u2003Posted Date", "Posted Date"),
    ],
)
def test_bank_headers_match_exactly(old: str, new: str, missing: str | None) -> None:
    data = f"{BANK_HEADER.replace(old, new)}\n{BANK_ROW}\n".encode()
    if missing is None:
        assert bank(data) == (1, [])
    else:
        assert _rejected(bank, data) == ("missing_columns", missing)


@pytest.mark.parametrize(
    "header",
    [
        "FECHA;Compra;VENTA",
        "Fécha;cómpra; venta ",
        "Fecha;Tipo de cambio de compra;Tipo  de  Cambio de VENTA",
        "Fecha;Tipo de cambio de compra;venta",
        "\u2003Fecha;compra;venta",
        "notas;Fecha;compra;venta",
    ],
)
def test_fx_headers_ignore_accents_case_and_spaces_and_accept_aliases(header: str) -> None:
    row = f"x;{BCCR_ROW}" if header.startswith("notas") else BCCR_ROW
    assert bccr(f"{header}\n{row}\n".encode()) == (2, [])


def test_fx_long_header_is_normalized_but_has_no_aliases() -> None:
    assert fx(f"{FX_HEADER.replace('rate', ' RÂTE ')}\n{FX_ROW}\n".encode()) == (1, [])
    data = f"{FX_HEADER.replace('date', 'fecha')}\n{FX_ROW}\n".encode()
    assert _rejected(fx, data) == ("missing_columns", "date")


@pytest.mark.parametrize(
    ("header", "missing"),
    [
        (PRICE_HEADER.upper(), None),
        (PRICE_HEADER.replace("close", " Close ", 1), None),
        (PRICE_HEADER.replace("date", "dáte"), "date"),
        (PRICE_HEADER.replace("currency", "curr ency"), "currency"),
    ],
)
def test_price_headers_ignore_case_only(header: str, missing: str | None) -> None:
    data = f"{header}\n{PRICE_ROW}\n".encode()
    if missing is None:
        assert prices(data) == (1, [])
    else:
        assert _rejected(prices, data) == ("missing_columns", missing)


def test_missing_columns_are_listed_sorted_for_banks_and_in_layout_order_for_market_data() -> None:
    assert _rejected(bank, b"Currency,Description\nUSD,x\n") == (
        "missing_columns",
        "Amount, Posted Date, Transaction Date, Transaction ID",
    )
    assert _rejected(fx, b"kind\nmid\n") == (
        "missing_columns",
        "date, base_currency, quote_currency, rate",
    )
    assert _rejected(prices, b"currency\nUSD\n") == ("missing_columns", "date, instrument, close")


def test_duplicate_columns_win_over_missing_ones_and_match_after_normalization() -> None:
    assert _rejected(bank, b"Amount,Amount\n1,1\n") == ("duplicate_columns", "Amount")
    assert _rejected(bank, b"Amount,amount\n1,1\n")[0] == "missing_columns"
    assert _rejected(fx, b"rate,R\xc3\x82TE\n1,1\n") == ("duplicate_columns", "rate")
    assert _rejected(bccr, b"compra;Tipo de cambio de compra\n1;1\n") == (
        "duplicate_columns",
        "compra",
    )
    assert _rejected(prices, b"close,CLOSE\n1,1\n") == ("duplicate_columns", "close")


@every_importer
def test_unmapped_columns_are_ignored_even_twice(
    read: Importer, sep: str, header: str, row: str
) -> None:
    data = f"{header}{sep}notes{sep}notes\n{row}{sep}a{sep}b\n".encode()
    count, errors = read(data)
    assert count > 0 and errors == []


# -- what counts as the header row ----------------------------------------------------------


def test_only_market_data_skips_comments_and_blank_lines_before_the_header() -> None:
    lead = "\n  # SYNTHETIC, comment\n , \n"
    assert fx(f"{lead}{FX_HEADER}\n{FX_ROW}\n".encode()) == (1, [])
    assert prices(f"{lead}{PRICE_HEADER}\n{PRICE_ROW}\n".encode()) == (1, [])
    assert _rejected(bank, f"\n{BANK_HEADER}\n{BANK_ROW}\n".encode())[0] == "missing_header"
    assert _rejected(bank, f"# x\n{BANK_HEADER}\n{BANK_ROW}\n".encode())[0] == "missing_columns"


def test_a_comment_after_the_header_is_a_normal_row() -> None:
    count, errors = prices(f"{PRICE_HEADER}\n# note\n".encode())
    assert count == 0 and (2, "date", "invalid_date") in errors


@every_importer
def test_byte_order_mark_and_row_numbers(read: Importer, sep: str, header: str, row: str) -> None:
    bad = row.replace("2026", "bad", 1)
    data = f"\ufeff{header}\r\n\r\n{row}\r\n{bad}\r\n".encode()
    count, errors = read(data)
    assert count > 0
    assert errors and {(number, code) for number, _, code in errors} == {(4, "invalid_date")}


def test_a_second_byte_order_mark_is_dropped_by_the_header_match_only() -> None:
    assert fx(f"\ufeff\ufeff{FX_HEADER}\n{FX_ROW}\n".encode()) == (1, [])
    assert prices(f"\ufeff\ufeff{PRICE_HEADER}\n{PRICE_ROW}\n".encode()) == (1, [])
    commented = f"\ufeff\ufeff# note\n{PRICE_HEADER}\n{PRICE_ROW}\n".encode()
    assert _rejected(prices, commented)[0] == "missing_columns"
    assert _rejected(bank, f"\ufeff\ufeff{BANK_HEADER}\n{BANK_ROW}\n".encode())[0] == (
        "missing_columns"
    )


# -- whole-file limits and errors -----------------------------------------------------------


@every_importer
def test_file_errors(read: Importer, sep: str, header: str, row: str) -> None:
    good = f"{header}\n{row}\n".encode()
    cases = [
        (b"", FileErrorCode.EMPTY_FILE),
        (b"\n\n", FileErrorCode.MISSING_HEADER),
        (b"%PDF-1.7 synthetic", FileErrorCode.SIGNATURE_MISMATCH),
        (good + b"\x00", FileErrorCode.BINARY_CONTENT),
        (good + b"\xe9\n", FileErrorCode.INVALID_ENCODING),
        (good + b'"open\n', FileErrorCode.MALFORMED_CSV),
        (b'"open\n', FileErrorCode.MALFORMED_CSV),
        ((sep * 256 + "\n").encode() + good, FileErrorCode.TOO_MANY_COLUMNS),
        (good + b"x" * 10_001 + b"\n", FileErrorCode.CELL_TOO_LARGE),
    ]
    for data, code in cases:
        assert _rejected(read, data)[0] == code.value


@every_importer
def test_column_and_cell_limits_are_inclusive(
    read: Importer, sep: str, header: str, row: str
) -> None:
    width = header.count(sep) + 1
    padded = f"{header}{sep * (256 - width)}\n{row}\n".encode()
    assert read(padded)[1] == []
    long_cell = f"{header}{sep}notes\n{row}{sep}{'x' * 10_000}\n".encode()
    assert read(long_cell)[1] == []


@every_importer
def test_row_limit_counts_the_header_only_for_market_data(
    read: Importer, sep: str, header: str, row: str
) -> None:
    allowed = 100_001 if read is bank else 100_000  # records, header and blank lines included
    start = f"{header}\n{row}\n"
    assert read((start + "\n" * (allowed - 2)).encode())[1] == []
    assert _rejected(read, (start + "\n" * (allowed - 1)).encode())[0] == "too_many_rows"


# -- cells ----------------------------------------------------------------------------------


@every_importer
def test_extra_cells_are_measured_against_the_header(
    read: Importer, sep: str, header: str, row: str
) -> None:
    assert read(f"{header}\n{row}{sep} {sep}\n".encode())[1] == []
    assert (2, None, "extra_cells") in read(f"{header}\n{row}{sep}x\n".encode())[1]
    # A header ending in separators widens the table for market data, not for bank files.
    errors = read(f"{header}{sep}\n{row}{sep}x\n".encode())[1]
    assert errors == ([(2, None, "extra_cells")] if read is bank else [])


@every_importer
def test_short_rows_report_the_missing_required_cells(
    read: Importer, sep: str, header: str, row: str
) -> None:
    first = row.split(sep)[0]
    expected: dict[Importer, Errors] = {
        bank: [
            (2, "Description", "missing_value"),
            (2, "Currency", "missing_value"),
            (2, "Amount", "missing_value"),
        ],
        fx: [
            (2, "base_currency", "missing_value"),
            (2, "quote_currency", "missing_value"),
            (2, "kind", "missing_value"),
            (2, "rate", "missing_value"),
            (2, "source", "missing_source"),
        ],
        bccr: [],
        prices: [
            (2, "instrument", "missing_value"),
            (2, "currency", "missing_value"),
            (2, "close", "missing_value"),
            (2, "source", "missing_source"),
        ],
    }
    if read is bank:
        first = f"{first}{sep}"
    assert read(f"{header}\n{first}\n".encode()) == (0, expected[read])


def test_market_data_also_trims_unicode_spaces_around_cells() -> None:
    fx_row = FX_ROW.replace("USD", "\u2003USD").replace("500", "500\u2003")
    assert fx(f"{FX_HEADER}\n{fx_row}\n\u2003,\u2003\n".encode()) == (1, [])
    bank_row = BANK_ROW.replace("USD", "\u2003USD")
    assert bank(f"{BANK_HEADER}\n{bank_row}\n".encode()) == (
        0,
        [(2, "Currency", "invalid_currency")],
    )


def test_every_error_of_a_row_is_reported_in_column_order() -> None:
    assert bank(f"{BANK_HEADER}\nbad,worse,,1.123456789,usd,T\n,,,,,\n".encode()) == (
        0,
        [
            (2, "Posted Date", "invalid_date"),
            (2, "Transaction Date", "invalid_date"),
            (2, "Description", "missing_value"),
            (2, "Currency", "invalid_currency"),
            (2, "Amount", "too_many_decimal_places"),
        ],
    )
    long_source = "S" * 65
    assert fx(f"{FX_HEADER}\nbad,usd,EUR,close,0,{long_source}\n".encode()) == (
        0,
        [
            (2, "date", "invalid_date"),
            (2, "base_currency", "invalid_currency"),
            (2, "quote_currency", "unsupported_currency"),
            (2, "kind", "invalid_kind"),
            (2, "rate", "rate_not_positive"),
            (2, "source", "value_too_long"),
            (2, "source", "missing_source"),
        ],
    )
    assert prices(f"{PRICE_HEADER}\nbad,US1,usd,1e3,0,{long_source}\n".encode()) == (
        0,
        [
            (2, "date", "invalid_date"),
            (2, "instrument", "invalid_instrument"),
            (2, "currency", "invalid_currency"),
            (2, "close", "invalid_decimal"),
            (2, "adjusted_close", "rate_not_positive"),
            (2, "source", "value_too_long"),
            (2, "source", "missing_source"),
        ],
    )
