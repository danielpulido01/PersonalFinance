"""Strict locale-aware Decimal and date parsing (synthetic values only)."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.ingestion.errors import CellError, RowErrorCode
from app.ingestion.parsing import (
    check_money,
    clean_text,
    date_from_cell,
    decimal_from_number,
    normalize_description,
    parse_currency,
    parse_date_text,
    parse_decimal_text,
)
from app.ingestion.profiles import NumberFormat

DOT = NumberFormat(decimal_separator=".", thousands_separator=",")
COMMA = NumberFormat(decimal_separator=",", thousands_separator=".")
COMMA_SPACE = NumberFormat(decimal_separator=",", thousands_separator="\u00a0")
PLAIN = NumberFormat(decimal_separator=".")
PARENS = NumberFormat(decimal_separator=".", thousands_separator=",", parentheses_negative=True)
SYMBOL = NumberFormat(decimal_separator=",", thousands_separator=".", currency_symbols=("₡",))


@pytest.mark.parametrize(
    ("raw", "fmt", "expected"),
    [
        ("1,234.56", DOT, "1234.56"),
        ("1234.56", DOT, "1234.56"),
        ("-1,234,567.89", DOT, "-1234567.89"),
        ("+12.50", DOT, "12.50"),
        ("1.234,56", COMMA, "1234.56"),
        ("1.234.567,8", COMMA, "1234567.8"),
        ("  -0,01 ", COMMA, "-0.01"),
        ("1\u00a0234,56", COMMA_SPACE, "1234.56"),
        ("(1,234.56)", PARENS, "-1234.56"),
        ("₡1.234,56", SYMBOL, "1234.56"),
        ("-₡ 5,00", SYMBOL, "-5.00"),
        ("5,00₡", SYMBOL, "5.00"),
        ("42", PLAIN, "42"),
    ],
)
def test_parse_decimal_valid(raw: str, fmt: NumberFormat, expected: str) -> None:
    value = parse_decimal_text(raw, fmt)
    assert value == Decimal(expected)
    assert str(value) == expected  # scale is preserved exactly


@pytest.mark.parametrize(
    ("raw", "fmt"),
    [
        ("1.234,56", DOT),  # wrong locale for the profile
        ("1,234.56", COMMA),
        ("12,34.56", DOT),  # bad grouping
        ("1,2345.00", DOT),
        ("1,234", PLAIN),  # grouping not allowed by the profile
        ("(5.00)", DOT),  # parentheses not enabled
        ("(-5.00)", PARENS),
        ("1.2.3", PLAIN),
        ("1e5", PLAIN),
        ("NaN", PLAIN),
        ("Infinity", PLAIN),
        ("$5.00", DOT),  # symbol not in profile
        ("--5", DOT),
        (".50", DOT),
        ("5.", DOT),
        ("", DOT),
        ("   ", DOT),
        ("١٢٣", PLAIN),  # non-ASCII digits
        ("1" * 65, PLAIN),
    ],
)
def test_parse_decimal_rejects(raw: str, fmt: NumberFormat) -> None:
    with pytest.raises(CellError) as info:
        parse_decimal_text(raw, fmt)
    assert info.value.code == RowErrorCode.INVALID_DECIMAL


def _format(value: Decimal, decimal_sep: str, thousands_sep: str | None) -> str:
    sign = "-" if value < 0 else ""
    integer, _, fraction = format(abs(value), "f").partition(".")
    if thousands_sep:
        groups = []
        while len(integer) > 3:
            groups.insert(0, integer[-3:])
            integer = integer[:-3]
        groups.insert(0, integer)
        integer = thousands_sep.join(groups)
    return sign + integer + (decimal_sep + fraction if fraction else "")


_decimals = st.decimals(
    min_value=Decimal("-9999999999999999.99999999"),
    max_value=Decimal("9999999999999999.99999999"),
    places=8,
    allow_nan=False,
    allow_infinity=False,
)
_locales = st.sampled_from(
    [(".", None), (".", ","), (".", " "), (".", "'"), (",", "."), (",", None), (",", "\u00a0")]
)


@given(value=_decimals, locale=_locales, grouped=st.booleans())
def test_parse_decimal_roundtrips_any_locale(
    value: Decimal, locale: tuple[str, str | None], grouped: bool
) -> None:
    decimal_sep, thousands_sep = locale
    fmt = NumberFormat(decimal_separator=decimal_sep, thousands_separator=thousands_sep)  # type: ignore[arg-type]
    text = _format(value, decimal_sep, thousands_sep if grouped else None)
    parsed = parse_decimal_text(text, fmt)
    assert parsed == value
    assert check_money(parsed) == value


@given(value=_decimals)
def test_wrong_locale_never_silently_parses_to_another_value(value: Decimal) -> None:
    """A dot-decimal string read with a comma-decimal profile either fails or is read strictly
    by the profile's explicit rule - never by guessing the other locale."""
    text = _format(value, ".", ",")
    try:
        parsed = parse_decimal_text(text, COMMA)
    except CellError:
        return
    assert parsed == Decimal(text.replace(".", "").replace(",", "."))


@given(text=st.text(max_size=30))
def test_parse_decimal_only_raises_cell_errors(text: str) -> None:
    for fmt in (DOT, COMMA, PARENS, SYMBOL):
        try:
            value = parse_decimal_text(text, fmt)
        except CellError as exc:
            assert exc.code == RowErrorCode.INVALID_DECIMAL
        else:
            assert value.is_finite()


def test_check_money_never_rounds() -> None:
    with pytest.raises(CellError) as info:
        check_money(Decimal("1.123456789"))
    assert info.value.code == RowErrorCode.TOO_MANY_DECIMAL_PLACES
    with pytest.raises(CellError) as info:
        check_money(Decimal("10") ** 16)
    assert info.value.code == RowErrorCode.DECIMAL_OUT_OF_RANGE


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(1234.56, "1234.56"), (0.1, "0.1"), (25430.5, "25430.5"), (7, "7"), (Decimal("1.10"), "1.10")],
)
def test_decimal_from_spreadsheet_number(raw: float | int | Decimal, expected: str) -> None:
    assert str(decimal_from_number(raw)) == expected


def test_decimal_from_number_rejects_bool_and_non_finite() -> None:
    with pytest.raises(CellError):
        decimal_from_number(True)
    with pytest.raises(CellError):
        decimal_from_number(float("nan"))
    with pytest.raises(CellError):
        decimal_from_number(float("inf"))


def test_parse_date_explicit_formats() -> None:
    assert parse_date_text("05/03/2026", ("%d/%m/%Y",)) == date(2026, 3, 5)
    assert parse_date_text("05/03/2026", ("%m/%d/%Y",)) == date(2026, 5, 3)
    assert parse_date_text(" 2026-03-05 ", ("%Y-%m-%d",)) == date(2026, 3, 5)
    # Two formats that agree are fine.
    assert parse_date_text("25/03/2026", ("%d/%m/%Y", "%m/%d/%Y")) == date(2026, 3, 25)


def test_parse_date_ambiguous_requires_explicit_profile() -> None:
    with pytest.raises(CellError) as info:
        parse_date_text("05/03/2026", ("%d/%m/%Y", "%m/%d/%Y"))
    assert info.value.code == RowErrorCode.AMBIGUOUS_DATE


@pytest.mark.parametrize("raw", ["2026-03-05", "31/02/2026", "05/03/26", "", "yesterday"])
def test_parse_date_invalid(raw: str) -> None:
    with pytest.raises(CellError) as info:
        parse_date_text(raw, ("%d/%m/%Y",))
    assert info.value.code == RowErrorCode.INVALID_DATE


def test_dates_out_of_range() -> None:
    with pytest.raises(CellError) as info:
        parse_date_text("01/01/1850", ("%d/%m/%Y",))
    assert info.value.code == RowErrorCode.DATE_OUT_OF_RANGE
    assert date_from_cell(datetime(2026, 3, 5, 13, 30)) == date(2026, 3, 5)  # noqa: DTZ001


def test_text_and_currency() -> None:
    assert clean_text("  Café  demo ") == "Café  demo"  # internal spacing preserved
    with pytest.raises(CellError) as info:
        clean_text("bad\x07bell")
    assert info.value.code == RowErrorCode.CONTROL_CHARACTERS
    with pytest.raises(CellError) as info:
        clean_text("x" * 1001)
    assert info.value.code == RowErrorCode.VALUE_TOO_LONG
    assert parse_currency(" CRC ") == "CRC"
    for raw, code in (
        ("usd", RowErrorCode.INVALID_CURRENCY),
        ("US$", RowErrorCode.INVALID_CURRENCY),
        ("EUR", RowErrorCode.UNSUPPORTED_CURRENCY),
    ):
        with pytest.raises(CellError) as info:
            parse_currency(raw)
        assert info.value.code == code


def test_normalize_description() -> None:
    assert normalize_description("  Pago   SERVICIO\telectrico ") == "pago servicio electrico"
    assert normalize_description("\uff23\uff21\uff26\uff25") == "cafe"  # NFKC full-width
