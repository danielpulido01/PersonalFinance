"""Shared types and helpers of the portfolio analytics (pure, no I/O)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Final, Literal

from app.core.money import DECIMAL_CONTEXT
from app.market_data.fx import (
    FxMissing,
    FxObservation,
    RateBasis,
    convert,
    resolve_rate,
)

#: ``calculation_version`` of the performance envelope.
CALCULATION_VERSION: Final = "portfolio-analytics-v2"

#: Returns and weights are decimal fractions (``0.05`` = 5 %) at this scale.
RATIO_QUANTUM: Final = Decimal("0.0000000001")

Status = Literal["available", "unavailable"]


def ratio_round(value: Decimal) -> Decimal:
    return value.quantize(RATIO_QUANTUM, rounding=ROUND_HALF_EVEN, context=DECIMAL_CONTEXT)


def divide(a: Decimal, b: Decimal) -> Decimal:
    return DECIMAL_CONTEXT.divide(a, b)


def multiply(a: Decimal, b: Decimal) -> Decimal:
    return DECIMAL_CONTEXT.multiply(a, b)


@dataclass(frozen=True, slots=True)
class Translation:
    """An amount translated into the reporting currency at an event-date reference rate."""

    amount: Decimal | None  # None when the rate is missing (never zero)
    rate_date: date | None
    stale: bool
    observation_ids: tuple[str, ...] = ()


def translate(
    amount: Decimal,
    currency: str,
    reporting_currency: str,
    day: date,
    fx: Sequence[FxObservation],
    *,
    stale_after_days: int,
) -> Translation:
    """Translate at the reference rate on ``day`` (latest observation ``<= day``, WI-10)."""
    rate = resolve_rate(
        fx,
        currency,
        reporting_currency,
        day,
        basis=RateBasis.REFERENCE,
        stale_after_days=stale_after_days,
    )
    converted = convert(amount, currency, reporting_currency, rate)
    if isinstance(converted, FxMissing) or isinstance(rate, FxMissing):
        return Translation(None, None, False)
    if currency == reporting_currency:
        return Translation(converted.amount, day, False)
    return Translation(
        converted.amount,
        rate.rate_date or day,
        rate.is_stale,
        tuple(str(i) for i in rate.observation_ids),
    )
