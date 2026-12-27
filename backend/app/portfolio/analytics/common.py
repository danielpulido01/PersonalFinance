"""Shared types and helpers of the portfolio analytics (pure, no I/O)."""

from __future__ import annotations

from decimal import ROUND_HALF_EVEN, Decimal
from typing import Final, Literal

from app.core.money import DECIMAL_CONTEXT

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
