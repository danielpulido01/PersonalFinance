"""Descriptive growth helpers for macro series. No forward fill, no interpolation.

A year-over-year change compares an observation with the observation dated exactly one year
earlier. If that earlier observation is absent (a gap) or missing (FRED ``"."`` -> ``None``), or
either value is missing, or the base is zero, the result is ``None``: unknown is never zero and
gaps are never bridged with a carried-forward value.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import date
from decimal import Decimal

from app.core.money import DECIMAL_CONTEXT

_HUNDRED = Decimal(100)


def one_year_earlier(day: date) -> date:
    """Same calendar day one year earlier (29 Feb maps to 28 Feb)."""
    try:
        return day.replace(year=day.year - 1)
    except ValueError:
        return day.replace(year=day.year - 1, day=28)


def yoy_pct_change(
    observations: Iterable[tuple[date, Decimal | None]],
) -> dict[date, Decimal | None]:
    """Percent change vs the same date one year earlier, per observation date.

    ``observations`` are ``(observation_date, value)`` pairs of one series in one view (latest or
    point-in-time). Returns ``{date: pct or None}`` for every input date, full precision (round
    only for presentation).
    """
    values: Mapping[date, Decimal | None] = dict(observations)
    out: dict[date, Decimal | None] = {}
    for day, value in values.items():
        base = values.get(one_year_earlier(day))
        if value is None or base is None or base == 0:
            out[day] = None
            continue
        out[day] = DECIMAL_CONTEXT.multiply(
            DECIMAL_CONTEXT.divide(DECIMAL_CONTEXT.subtract(value, base), base), _HUNDRED
        )
    return out
