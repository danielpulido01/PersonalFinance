"""FIFO lot allocation (pure functions; blueprint section 3 ``cost_lot``/``lot_disposal``, 6).

Lots are consumed first-in-first-out within one account and instrument. A lot either has a
known cost (``cost_remaining`` is a ``Decimal``) or an unknown one (``None``): unknown basis is
never fabricated, so any sale that touches an unknown-cost lot, or that sells more than the open
lots hold (opening position not in the imported history), has an *incomplete basis* and its
realized gain/loss is unavailable.

Cost is allocated proportionally to the quantity taken from a lot, rounded to the money scale
(8 dp, ``ROUND_HALF_EVEN``); the slice that empties a lot takes exactly the cost that is left,
so the allocations of a lot always add up to its original cost (no rounding drift).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Final

from app.core.money import DECIMAL_CONTEXT

#: ``cost_lot.basis_quality`` values.
BASIS_KNOWN: Final = "known"
BASIS_UNKNOWN: Final = "unknown"
#: ``lot_disposal.policy_version`` of the FIFO policy.
LOT_POLICY_VERSION: Final = "fifo-2026.1"

_MONEY_QUANTUM: Final = Decimal("0.00000001")


def money_round(value: Decimal) -> Decimal:
    return value.quantize(_MONEY_QUANTUM, rounding=ROUND_HALF_EVEN, context=DECIMAL_CONTEXT)


@dataclass(frozen=True)
class OpenLot:
    """An open lot as FIFO sees it. ``cost_remaining`` is ``None`` when the basis is unknown."""

    id: uuid.UUID
    remaining_quantity: Decimal
    cost_remaining: Decimal | None


@dataclass(frozen=True)
class LotSlice:
    """Quantity taken from one lot and the cost allocated to it (``None``: unknown basis)."""

    lot_id: uuid.UUID
    quantity: Decimal
    allocated_cost: Decimal | None


@dataclass(frozen=True)
class FifoAllocation:
    slices: tuple[LotSlice, ...]
    #: Quantity sold beyond the open lots (no acquisition in the imported history).
    shortfall: Decimal

    @property
    def basis_complete(self) -> bool:
        return self.shortfall == 0 and all(s.allocated_cost is not None for s in self.slices)

    @property
    def allocated_cost(self) -> Decimal | None:
        """Total cost of the disposed quantity, or ``None`` when any part is unknown."""
        if not self.basis_complete:
            return None
        return sum((s.allocated_cost or Decimal(0) for s in self.slices), Decimal(0))


def allocate_fifo(lots: Sequence[OpenLot], quantity: Decimal) -> FifoAllocation:
    """Take ``quantity`` (> 0) from ``lots`` in the given (FIFO) order."""
    if quantity <= 0:
        raise ValueError("quantity to dispose must be positive")
    left = quantity
    slices: list[LotSlice] = []
    for lot in lots:
        if left == 0:
            break
        if lot.remaining_quantity <= 0:
            continue
        take = min(left, lot.remaining_quantity)
        cost: Decimal | None
        if lot.cost_remaining is None:
            cost = None
        elif take == lot.remaining_quantity:
            cost = lot.cost_remaining
        else:
            cost = money_round(
                DECIMAL_CONTEXT.divide(
                    DECIMAL_CONTEXT.multiply(lot.cost_remaining, take), lot.remaining_quantity
                )
            )
        slices.append(LotSlice(lot.id, take, cost))
        left -= take
    return FifoAllocation(tuple(slices), left)


def pro_rata(total: Decimal, weights: Sequence[Decimal]) -> list[Decimal]:
    """Split ``total`` by ``weights`` at money scale; the last share takes the remainder."""
    if not weights:
        return []
    whole = sum(weights, Decimal(0))
    if whole == 0:
        raise ValueError("weights must not sum to zero")
    shares: list[Decimal] = []
    for w in weights[:-1]:
        shares.append(
            money_round(DECIMAL_CONTEXT.divide(DECIMAL_CONTEXT.multiply(total, w), whole))
        )
    shares.append(total - sum(shares, Decimal(0)))
    return shares
