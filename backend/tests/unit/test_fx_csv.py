"""FX CSV parsing (long and BCCR-shaped layouts) on SYNTHETIC data."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from app.ingestion.errors import FileErrorCode, ImportFileError
from app.market_data.fx import USD_CRC, CurrencyPair
from app.market_data.fx_csv import FxCsvLayout, FxCsvParseResult, parse_fx_csv
from app.market_data.models import PriceKind

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "market_data"
D = Decimal
HEADER = "date,base_currency,quote_currency,kind,rate,source,source_uri\n"


def _long(body: str) -> FxCsvParseResult:
    return parse_fx_csv((HEADER + body).encode())


def test_bccr_fixture_parses_buy_and_sell_with_source_attribution() -> None:
    data = (FIXTURES / "synthetic_bccr_usd_crc.csv").read_bytes()
    result = parse_fx_csv(
        data,
        layout=FxCsvLayout.BCCR,
        default_source="SYNTHETIC-BCCR",
        default_source_uri="https://example.invalid/synthetic-bccr",
    )
    assert result.errors == []
    assert result.records_read == 6
    assert len(result.rows) == 10  # 5 dated rows x buy/sell; the blank 08/01 row yields none
    first_buy, first_sell = result.rows[0], result.rows[1]
    assert (first_buy.pair, first_buy.rate_date, first_buy.kind, first_buy.rate) == (
        USD_CRC,
        date(2026, 1, 2),
        PriceKind.BUY,
        D("500.00"),
    )
    assert first_sell.kind is PriceKind.SELL and first_sell.rate == D("510.00")
    assert {r.source for r in result.rows} == {"SYNTHETIC-BCCR"}
    assert {r.source_uri for r in result.rows} == {"https://example.invalid/synthetic-bccr"}
    assert date(2026, 1, 8) not in {r.rate_date for r in result.rows}


def test_bccr_layout_requires_source() -> None:
    data = (FIXTURES / "synthetic_bccr_usd_crc.csv").read_bytes()
    result = parse_fx_csv(data, layout=FxCsvLayout.BCCR)
    assert result.rows == [] and {e.code for e in result.errors} == {"missing_source"}


def test_long_fixture_parses_every_kind() -> None:
    result = parse_fx_csv((FIXTURES / "synthetic_fx_long.csv").read_bytes())
    assert result.errors == []
    assert [r.kind for r in result.rows] == [
        PriceKind.REFERENCE,
        PriceKind.REFERENCE,
        PriceKind.ACTUAL,
        PriceKind.MID,
    ]
    assert result.rows[0].source_uri == "https://example.invalid/synthetic-fx"
    assert result.rows[2].source == "SYNTHETIC-BANK" and result.rows[2].source_uri is None


def test_default_source_fills_blank_cells_and_missing_source_is_an_error() -> None:
    result = parse_fx_csv(
        b"date,base_currency,quote_currency,kind,rate\n2026-01-02,USD,CRC,mid,500\n",
        default_source="SYNTHETIC-FORM",
    )
    assert result.rows[0].source == "SYNTHETIC-FORM"
    missing = _long("2026-01-02,USD,CRC,mid,500,,\n")
    assert [(e.row, e.column, e.code) for e in missing.errors] == [(2, "source", "missing_source")]


@pytest.mark.parametrize(
    ("row", "column", "code"),
    [
        ("02/01/2026,USD,CRC,mid,500,S,", "date", "invalid_date"),
        ("2026-01-02,USD,USD,mid,500,S,", "quote_currency", "same_currency_pair"),
        ("2026-01-02,USD,EUR,mid,500,S,", "quote_currency", "unsupported_currency"),
        ("2026-01-02,USD,CRC,close,500,S,", "kind", "invalid_kind"),
        ("2026-01-02,USD,CRC,mid,0,S,", "rate", "rate_not_positive"),
        ("2026-01-02,USD,CRC,mid,-5,S,", "rate", "rate_not_positive"),
        ("2026-01-02,USD,CRC,mid,500.1234567890123,S,", "rate", "too_many_decimal_places"),
        ("2026-01-02,USD,CRC,mid,500;1,S,", "rate", "invalid_decimal"),
        ("2026-01-02,USD,CRC,mid,,S,", "rate", "missing_value"),
        ("2026-01-02,USD,CRC,mid,500,S,,extra", None, "extra_cells"),
    ],
)
def test_row_errors_are_reported_with_row_and_column(row: str, column: str, code: str) -> None:
    result = _long(row + "\n")
    assert result.rows == []
    assert (2, column, code) in [(e.row, e.column, e.code) for e in result.errors]


@pytest.mark.parametrize("trailing", [",", ",,", ", "])
def test_trailing_separators_are_not_extra_cells(trailing: str) -> None:
    result = _long(f"2026-01-02,USD,CRC,mid,500,S,{trailing}\n")
    assert result.errors == [] and result.rows[0].rate == D("500")


def test_bccr_trailing_separator_is_accepted() -> None:
    result = parse_fx_csv(
        b"fecha;compra;venta\n02/01/2026;500,00;510,00;\n",
        layout=FxCsvLayout.BCCR,
        default_source="SYNTHETIC-BCCR",
    )
    assert result.errors == [] and [r.rate for r in result.rows] == [D("500"), D("510")]


def test_kinds_are_case_insensitive_and_extra_columns_ignored() -> None:
    result = parse_fx_csv(
        b"Date,Base_Currency,Quote_Currency,Kind,Rate,Source,notes\n"
        b"2026-01-02,USD,CRC,Reference,500,S,anything\n"
    )
    assert result.errors == [] and result.rows[0].kind is PriceKind.REFERENCE


def test_inverse_pair_rows_are_kept_in_their_own_orientation() -> None:
    result = _long("2026-01-02,CRC,USD,reference,0.002,S,\n")
    assert result.rows[0].pair == CurrencyPair("CRC", "USD")


def test_duplicates_collapse_and_conflicts_are_errors() -> None:
    same = _long("2026-01-02,USD,CRC,mid,500.10,S,\n2026-01-02,USD,CRC,mid,500.1,S,\n")
    assert len(same.rows) == 1 and same.duplicates_collapsed == 1 and same.errors == []
    conflict = _long("2026-01-02,USD,CRC,mid,500,S,\n2026-01-02,USD,CRC,mid,501,S,\n")
    assert [(e.row, e.code) for e in conflict.errors] == [(3, "conflicting_duplicate")]


@pytest.mark.parametrize(
    ("data", "code"),
    [
        (b"", FileErrorCode.EMPTY_FILE),
        (b"# only a comment\n\n", FileErrorCode.MISSING_HEADER),
        (b"date,rate\n2026-01-02,500\n", FileErrorCode.MISSING_COLUMNS),
        (HEADER.replace("source_uri", "rate").encode(), FileErrorCode.DUPLICATE_COLUMNS),
        (b"\xff\xfe" + HEADER.encode("utf-16-le"), FileErrorCode.BINARY_CONTENT),
        (HEADER.encode() + b"2026-01-02,USD,CRC,mid,\xe9,S,\n", FileErrorCode.INVALID_ENCODING),
        (b"PK\x03\x04rest", FileErrorCode.SIGNATURE_MISMATCH),
        (HEADER.encode() + b'"unterminated\n', FileErrorCode.MALFORMED_CSV),
    ],
)
def test_file_level_errors(data: bytes, code: FileErrorCode) -> None:
    with pytest.raises(ImportFileError) as info:
        parse_fx_csv(data)
    assert info.value.code is code


def test_bccr_rejects_dot_decimals_and_iso_dates() -> None:
    data = b"Fecha;compra;venta\n2026-01-02;500.00;510,00\n"
    result = parse_fx_csv(data, layout=FxCsvLayout.BCCR, default_source="S")
    assert {(e.column, e.code) for e in result.errors} == {
        ("fecha", "invalid_date"),
        ("compra", "invalid_decimal"),
    }
