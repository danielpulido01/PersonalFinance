"""The one percent-change definition for research output (macro API and assistant)."""

from __future__ import annotations

from decimal import Decimal

from app.core.money import DECIMAL_CONTEXT

_HUNDRED = Decimal(100)


def percent_change(earlier: Decimal, later: Decimal) -> Decimal | None:
    """``(later - earlier) / |earlier| * 100`` at full precision; ``None`` for a zero base.

    Dividing by the absolute base keeps the sign equal to the direction of the move when the base
    is negative (e.g. a yield spread): -2 to -1 is +50, -1 to -2 is -100.
    """
    if earlier == 0:
        return None
    change = DECIMAL_CONTEXT.subtract(later, earlier)
    return DECIMAL_CONTEXT.multiply(DECIMAL_CONTEXT.divide(change, abs(earlier)), _HUNDRED)
