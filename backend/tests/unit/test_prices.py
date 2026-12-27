"""Price CSV parsing and pure as-of price lookup (SYNTHETIC values only)."""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal

import pytest

from app.ingestion.errors import ImportFileError
from app.market_data.prices import (
    PriceMissing,
    PriceMissingReason,
    PriceObservation,
    ResolvedPrice,
    lookup_price,
)
from app.market_data.prices_csv import InstrumentKey, parse_instrument_key, parse_prices_csv

HEADER = "date,instrument,currency,close,adjusted_close,source\n"


def test_parses_rows_with_optional_adjusted_close_and_default_source() -> None:
    data = (
        "# SYNTHETIC prices\n" + HEADER + "2026-01-02,ISIN:us0000000001,USD,101.25,100.90,S1\n"
        "2026-01-02,ticker_exchange:syna:nasdaq,USD,20,,\n"
        "2026-01-03,IBKR_CONID:12345,CRC,5000.5,,S2\n"
    ).encode()
    result = parse_prices_csv(data, default_source="DEFAULT")
    assert result.errors == []
    assert result.records_read == 3
    first, second, third = result.rows
    assert first.instrument == InstrumentKey("ISIN", "US0000000001")
    assert (first.close, first.adjusted_close, first.source) == (
        Decimal("101.25"),
        Decimal("100.90"),
        "S1",
    )
    assert second.instrument == InstrumentKey("ticker_exchange", "SYNA:NASDAQ")
    assert (second.adjusted_close, second.source) == (None, "DEFAULT")
    assert (third.currency, third.price_date) == ("CRC", date(2026, 1, 3))


@pytest.mark.parametrize(
    ("row", "column", "code"),
    [
        ("2026-01-02,ISIN:US0000000001,USD,0,,S", "close", "rate_not_positive"),
        ("2026-01-02,ISIN:US0000000001,USD,-1,,S", "close", "rate_not_positive"),
        ("2026-01-02,ISIN:US0000000001,USD,10,-2,S", "adjusted_close", "rate_not_positive"),
        ("2026-01-02,ISIN:US0000000001,USD,,,S", "close", "missing_value"),
        ("2026-01-02,US0000000001,USD,10,,S", "instrument", "invalid_instrument"),
        ("2026-01-02,FOO:1,USD,10,,S", "instrument", "invalid_instrument"),
        ("2026-01-02,ISIN:US0000000001,USD,10,,", "source", "missing_source"),
    ],
)
def test_row_errors(row: str, column: str, code: str) -> None:
    result = parse_prices_csv((HEADER + row + "\n").encode())
    assert [(e.column, e.code) for e in result.errors] == [(column, code)]
    assert result.rows == []


def test_trailing_separator_is_not_an_extra_cell() -> None:
    row = "2026-01-02,ISIN:US0000000001,USD,10"
    padding = "," * (HEADER.count(",") - row.count(","))
    accepted = parse_prices_csv(f"{HEADER}{row}{padding},\n".encode(), default_source="S")
    assert accepted.errors == [] and len(accepted.rows) == 1
    rejected = parse_prices_csv(f"{HEADER}{row}{padding},extra\n".encode(), default_source="S")
    assert [(e.row, e.code) for e in rejected.errors] == [(2, "extra_cells")]


def test_duplicates_collapse_and_conflicts_are_errors() -> None:
    data = (
        HEADER + "2026-01-02,ISIN:US0000000001,USD,10,,S\n"
        "2026-01-02,ISIN:US0000000001,USD,10.0,,S\n"
        "2026-01-02,ISIN:US0000000001,USD,11,,S\n"
    ).encode()
    result = parse_prices_csv(data)
    assert result.duplicates_collapsed == 1
    assert [(e.row, e.code) for e in result.errors] == [(4, "conflicting_duplicate")]


def test_missing_columns_reject_the_file() -> None:
    with pytest.raises(ImportFileError):
        parse_prices_csv(b"date,instrument,close\n2026-01-02,ISIN:US0000000001,1\n")


def test_ticker_exchange_needs_both_parts() -> None:
    with pytest.raises(ValueError, match="invalid_instrument"):
        parse_instrument_key("ticker_exchange:SYNA")


INSTRUMENT = uuid.uuid4()


def _obs(
    day: date, close: str, source: str = "S", revision: int = 1, **kw: object
) -> PriceObservation:
    return PriceObservation(
        INSTRUMENT, day, "USD", Decimal(close), source, revision, id=uuid.uuid4(), **kw
    )  # type: ignore[arg-type]


def test_lookup_uses_latest_close_on_or_before_as_of_never_future() -> None:
    obs = [_obs(date(2026, 1, 2), "10"), _obs(date(2026, 1, 5), "11"), _obs(date(2026, 1, 9), "99")]
    found = lookup_price(obs, INSTRUMENT, date(2026, 1, 7))
    assert isinstance(found, ResolvedPrice)
    assert (found.close, found.price_date, found.age_days, found.is_stale) == (
        Decimal("11"),
        date(2026, 1, 5),
        2,
        False,
    )


def test_lookup_labels_stale_prices() -> None:
    found = lookup_price([_obs(date(2026, 1, 2), "10")], INSTRUMENT, date(2026, 1, 20))
    assert isinstance(found, ResolvedPrice)
    assert found.is_stale and found.age_days == 18


def test_lookup_never_uses_adjusted_close() -> None:
    obs = [_obs(date(2026, 1, 2), "10", adjusted_close=Decimal("7.5"))]
    found = lookup_price(obs, INSTRUMENT, date(2026, 1, 2))
    assert isinstance(found, ResolvedPrice) and found.close == Decimal("10")


def test_lookup_keeps_only_latest_revision_and_breaks_ties_by_source() -> None:
    obs = [
        _obs(date(2026, 1, 2), "10", "B", 1),
        _obs(date(2026, 1, 2), "12", "B", 2),
        _obs(date(2026, 1, 2), "11", "C", 1),
    ]
    found = lookup_price(obs, INSTRUMENT, date(2026, 1, 2))
    assert isinstance(found, ResolvedPrice)
    assert (found.observation.source, found.close) == ("B", Decimal("12"))


def test_missing_reasons() -> None:
    nothing = lookup_price([], INSTRUMENT, date(2026, 1, 2))
    future = lookup_price([_obs(date(2026, 2, 1), "10")], INSTRUMENT, date(2026, 1, 2))
    assert isinstance(nothing, PriceMissing) and nothing.reason is PriceMissingReason.NO_OBSERVATION
    assert isinstance(future, PriceMissing) and future.reason is PriceMissingReason.ONLY_FUTURE


def test_non_positive_observation_is_rejected() -> None:
    with pytest.raises(ValueError, match="close_not_positive"):
        _obs(date(2026, 1, 2), "0")
