"""Decimal money helpers and Pydantic decimal/currency types."""

from __future__ import annotations

from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import BaseModel, TypeAdapter, ValidationError

from app.core.money import (
    CurrencyCode,
    DecimalStr,
    MoneyError,
    MoneyStr,
    QuantityStr,
    RateStr,
    decimal_to_str,
    round_presentation,
    to_decimal,
    to_storage_money,
    to_storage_rate,
)


class Amount(BaseModel):
    amount: MoneyStr
    currency: CurrencyCode


@pytest.mark.parametrize("value", ["NaN", "nan", "Infinity", "-inf", "sNaN"])
def test_non_finite_rejected(value: str) -> None:
    with pytest.raises(MoneyError):
        to_decimal(value)
    with pytest.raises(MoneyError):
        to_decimal(Decimal(value))


@pytest.mark.parametrize("value", [1.1, 0.0, True, None, b"1", "", "  ", "1,000.00", "abc"])
def test_invalid_inputs_rejected(value: object) -> None:
    with pytest.raises(MoneyError):
        to_decimal(value)


def test_exact_parsing_keeps_scale() -> None:
    assert to_decimal(" 1.10 ") == Decimal("1.10")
    assert str(to_decimal("1.10")) == "1.10"
    assert to_decimal(7) == Decimal(7)


def test_storage_money_rejects_silent_rounding() -> None:
    assert to_storage_money("12.34567891") == Decimal("12.34567891")
    with pytest.raises(MoneyError, match="too_many_decimal_places"):
        to_storage_money("0.123456789")
    with pytest.raises(MoneyError, match="decimal_out_of_range"):
        to_storage_money("1" + "0" * 16)
    assert to_storage_money("9" * 16) == Decimal("9" * 16)


def test_storage_rate_must_be_positive() -> None:
    assert to_storage_rate("505.123456789012") == Decimal("505.123456789012")
    for bad in ("0", "-1"):
        with pytest.raises(MoneyError, match="rate_not_positive"):
            to_storage_rate(bad)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("0.125", "0.12"),  # half-even: ties go to the even digit
        ("0.135", "0.14"),
        ("2.675", "2.68"),
        ("-0.125", "-0.12"),
        ("-0.001", "0.00"),  # no negative zero in output
        ("1E+3", "1000.00"),
    ],
)
def test_round_presentation_half_even(value: str, expected: str) -> None:
    assert decimal_to_str(round_presentation(Decimal(value))) == expected


def test_decimal_to_str_plain_notation() -> None:
    assert decimal_to_str(Decimal("1E+3")) == "1000"
    assert decimal_to_str(Decimal("1E-10")) == "0.0000000001"
    assert decimal_to_str(Decimal("-0.00")) == "0.00"


def test_pydantic_money_serializes_as_string_and_rejects_float() -> None:
    model = Amount.model_validate({"amount": "100.50", "currency": "CRC"})
    assert model.amount == Decimal("100.50")
    assert model.model_dump(mode="json") == {"amount": "100.50", "currency": "CRC"}
    assert Amount.model_validate_json('{"amount": "5", "currency": "USD"}').amount == 5
    with pytest.raises(ValidationError):
        Amount.model_validate_json('{"amount": 100.5, "currency": "USD"}')
    with pytest.raises(ValidationError):
        Amount.model_validate({"amount": "NaN", "currency": "USD"})
    with pytest.raises(ValidationError):
        Amount.model_validate({"amount": "1", "currency": "usd"})


def test_json_schema_declares_strings() -> None:
    schema = Amount.model_json_schema()
    assert schema["properties"]["amount"]["type"] == "string"
    assert schema["properties"]["currency"]["pattern"] == "^[A-Z]{3}$"


def test_quantity_and_rate_types() -> None:
    assert TypeAdapter(QuantityStr).validate_python("0.000000000001") == Decimal("1E-12")
    with pytest.raises(ValidationError):
        TypeAdapter(QuantityStr).validate_python("0.0000000000001")
    with pytest.raises(ValidationError):
        TypeAdapter(RateStr).validate_python("0")
    assert TypeAdapter(DecimalStr).dump_python(Decimal("1E+2"), mode="json") == "100"


@given(
    st.decimals(
        allow_nan=False,
        allow_infinity=False,
        places=8,
        min_value=Decimal("-1e15"),
        max_value=Decimal("1e15"),
    )
)
def test_money_string_round_trip(value: Decimal) -> None:
    adapter = TypeAdapter(MoneyStr)
    dumped = adapter.dump_python(value, mode="json")
    assert isinstance(dumped, str)
    assert adapter.validate_python(dumped) == value
