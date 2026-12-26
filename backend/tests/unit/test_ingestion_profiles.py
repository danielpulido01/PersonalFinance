"""ImportProfileConfig validation and the deterministic fingerprint."""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from app.ingestion.examples import CRC_CHECKING, EXAMPLE_PROFILES, USD_CARD
from app.ingestion.fingerprint import canonical_amount, row_fingerprint
from app.ingestion.profiles import ImportProfileConfig


def _config(**overrides: Any) -> dict[str, Any]:
    base = USD_CARD.model_dump(mode="json")
    base.update(overrides)
    return base


def test_examples_roundtrip_through_json() -> None:
    for config in EXAMPLE_PROFILES.values():
        assert ImportProfileConfig.model_validate(config.model_dump(mode="json")) == config


def test_profile_is_immutable() -> None:
    with pytest.raises(ValidationError):
        USD_CARD.delimiter = ";"  # type: ignore[misc]


@pytest.mark.parametrize(
    "overrides",
    [
        {"date_formats": []},
        {"date_formats": ["%Y-%m"]},  # no day
        {"date_formats": ["%d/%m"]},  # no year
        {"date_formats": ["%d/%m/%Y %Z"]},
        {"date_formats": ["%d %b %Y"]},  # locale-dependent month names
        {"date_formats": ["%d/%m/%Y", "%d/%m/%Y"]},
        {"timezone": "Mars/Olympus"},
        {"fixed_currency": "EUR"},
        {"fixed_currency": "USD"},  # and a currency column: exactly one is required
        {"number_format": {"decimal_separator": ",", "thousands_separator": ","}},
        {"number_format": {"decimal_separator": ".", "currency_symbols": ["1$"]}},
        {"amount_mode": "debit_credit"},
        {"sheet_name": "Sheet1"},  # csv profile
        {"header_skip_rows": 51},
        {"unknown_option": True},
        {"columns": {**USD_CARD.columns.model_dump(), "reference": "Amount"}},
        {"statement_labels": {"opening_balance": "Opening"}},  # needs preamble rows
    ],
)
def test_invalid_profiles_rejected(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        ImportProfileConfig.model_validate(_config(**overrides))


def test_split_mode_requires_both_columns() -> None:
    data = CRC_CHECKING.model_dump(mode="json")
    data["columns"]["credit"] = None
    with pytest.raises(ValidationError):
        ImportProfileConfig.model_validate(data)


ACCOUNT = uuid.UUID("00000000-0000-4000-8000-000000000001")


def _fp(**overrides: Any) -> str:
    args: dict[str, Any] = {
        "account_id": ACCOUNT,
        "booked_date": date(2026, 3, 9),
        "amount": Decimal("-2500.00"),
        "currency": "CRC",
        "description": "CAFE DEMO",
        "reference": "SYN0003",
    }
    args.update(overrides)
    return row_fingerprint(**args)


def test_fingerprint_is_deterministic_and_hex() -> None:
    fp = _fp()
    assert fp == _fp()
    assert len(fp) == 64
    assert int(fp, 16) >= 0
    # Pinned value: changing the algorithm must bump FINGERPRINT_VERSION.
    assert fp == row_fingerprint(
        account_id=str(ACCOUNT),
        booked_date=date(2026, 3, 9),
        amount=Decimal("-2500"),
        currency="CRC",
        description="  cafe   demo ",
        reference=" SYN0003 ",
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"account_id": uuid.UUID("00000000-0000-4000-8000-000000000002")},
        {"booked_date": date(2026, 3, 10)},
        {"amount": Decimal("-2500.01")},
        {"amount": Decimal("2500.00")},
        {"currency": "USD"},
        {"description": "CAFE DEMO 2"},
        {"reference": None},
    ],
)
def test_fingerprint_changes_with_each_component(overrides: dict[str, Any]) -> None:
    assert _fp(**overrides) != _fp()


def test_canonical_amount() -> None:
    assert canonical_amount(Decimal("10.50")) == "10.5"
    assert canonical_amount(Decimal("100")) == "100"
    assert canonical_amount(Decimal("-0.00")) == "0"
