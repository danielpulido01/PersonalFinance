"""Deterministic calculations over cited structured sources (no model arithmetic).

Full precision (:data:`app.core.money.DECIMAL_CONTEXT`); rounding only happens when a claim is
rendered. A percent change with a zero or missing base is not computed (unknown, never zero).
"""

from __future__ import annotations

from decimal import Decimal

from app.core.money import DECIMAL_CONTEXT
from app.research.assistant.schemas import Calculation, Evidence

_HUNDRED = Decimal(100)


class CalculationBook:
    """Assigns stable calculation IDs (``K1``, ``K2`` ...) in creation order."""

    def __init__(self) -> None:
        self.items: list[Calculation] = []

    def _next_id(self) -> str:
        return f"K{len(self.items) + 1}"

    def difference(self, earlier: Evidence, later: Evidence, label: str) -> Calculation | None:
        if earlier.value is None or later.value is None:
            return None
        calc = Calculation(
            calculation_id=self._next_id(),
            kind="difference",
            description=f"Change in {label}",
            formula=f"{later.source_id} - {earlier.source_id}",
            inputs=[earlier.source_id, later.source_id],
            result=DECIMAL_CONTEXT.subtract(later.value, earlier.value),
            unit=later.unit or "",
        )
        self.items.append(calc)
        return calc

    def percent_change(self, earlier: Evidence, later: Evidence, label: str) -> Calculation | None:
        if earlier.value is None or later.value is None or earlier.value == 0:
            return None
        change = DECIMAL_CONTEXT.subtract(later.value, earlier.value)
        result = DECIMAL_CONTEXT.multiply(
            DECIMAL_CONTEXT.divide(change, abs(earlier.value)), _HUNDRED
        )
        calc = Calculation(
            calculation_id=self._next_id(),
            kind="percent_change",
            description=f"Percent change in {label}",
            formula=f"({later.source_id} - {earlier.source_id}) / |{earlier.source_id}| * 100",
            inputs=[earlier.source_id, later.source_id],
            result=result,
            unit="percent",
        )
        self.items.append(calc)
        return calc
