"""Year-over-year helper: no forward fill across gaps or missing values (synthetic values)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from app.research.fred.analytics import one_year_earlier, yoy_pct_change


def test_yoy_basic() -> None:
    result = yoy_pct_change([(date(2023, 1, 1), Decimal(200)), (date(2024, 1, 1), Decimal(210))])
    assert result == {date(2023, 1, 1): None, date(2024, 1, 1): Decimal(5)}


def test_yoy_null_across_gaps_and_missing_values() -> None:
    obs = [
        (date(2023, 1, 1), Decimal(100)),
        (date(2023, 2, 1), None),  # FRED "." in the base year
        # 2023-03-01 absent entirely (gap)
        (date(2023, 4, 1), Decimal(0)),  # zero base: undefined growth
        (date(2023, 5, 1), Decimal(100)),
        (date(2024, 1, 1), Decimal(103)),
        (date(2024, 2, 1), Decimal(104)),
        (date(2024, 3, 1), Decimal(105)),
        (date(2024, 4, 1), Decimal(106)),
        (date(2024, 5, 1), None),  # missing current value
    ]
    result = yoy_pct_change(obs)
    assert result[date(2024, 1, 1)] == Decimal(3)
    # No forward fill: Feb's base is missing, Mar has no base, Apr base is zero, May is missing.
    assert result[date(2024, 2, 1)] is None
    assert result[date(2024, 3, 1)] is None
    assert result[date(2024, 4, 1)] is None
    assert result[date(2024, 5, 1)] is None


def test_yoy_exact_decimal() -> None:
    result = yoy_pct_change([(date(2023, 6, 1), Decimal("3")), (date(2024, 6, 1), Decimal("4"))])
    assert result[date(2024, 6, 1)] == Decimal("33.333333333333333333333333333333333333")


def test_leap_day() -> None:
    assert one_year_earlier(date(2024, 2, 29)) == date(2023, 2, 28)
    assert one_year_earlier(date(2024, 3, 1)) == date(2023, 3, 1)
