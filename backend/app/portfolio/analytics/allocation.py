"""Allocation (blueprint 6 "Allocation"). Pure, no I/O.

``weight = line market value / total positive portfolio value`` where the denominator is the
sum of the **known** reporting values of the valuation lines (securities and broker cash).

* Cash is its own line (``kind='cash'``) with its own weight, never merged into a security.
* Short positions (negative quantity) and leverage (negative broker cash, i.e. a margin loan)
  are not supported: the allocation is unavailable with a reason rather than producing weights
  that exceed 100 % or go negative.
* Only known coverage: lines without a reporting value are excluded from the denominator and
  listed in ``excluded``; ``coverage`` is then ``partial`` and the weights describe the known
  part only (they are not the true portfolio weights).
* Weights are rounded independently (``RATIO_QUANTUM``), so they may not add up to exactly 1.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Final, Literal

from app.portfolio.analytics.common import Status, divide, ratio_round
from app.portfolio.valuation import ValuationLine

ALLOCATION_METHOD: Final = "market_value_over_total_positive_known_value"
SHORT_UNSUPPORTED: Final = "short_position_unsupported"
LEVERAGE_UNSUPPORTED: Final = "leverage_unsupported"
NO_POSITIVE_VALUE: Final = "no_positive_known_value"


@dataclass(frozen=True, slots=True)
class AllocationItem:
    kind: Literal["security", "cash"]
    account_id: uuid.UUID
    instrument_id: uuid.UUID | None
    symbol: str | None
    native_currency: str
    market_value: Decimal
    weight: Decimal


@dataclass(frozen=True, slots=True)
class ExcludedLine:
    kind: Literal["security", "cash"]
    account_id: uuid.UUID
    instrument_id: uuid.UUID | None
    reason: str | None


@dataclass(frozen=True, slots=True)
class AllocationResult:
    status: Status
    method: str
    coverage: Literal["complete", "partial"]
    denominator: Decimal | None
    items: tuple[AllocationItem, ...]
    excluded: tuple[ExcludedLine, ...]
    reason: str | None = None
    securities_weight: Decimal | None = None
    cash_weight: Decimal | None = None


def compute_allocation(lines: Sequence[ValuationLine]) -> AllocationResult:
    excluded = tuple(
        ExcludedLine(x.kind, x.account_id, x.instrument_id, x.quality_reason)
        for x in lines
        if x.reporting_value is None
    )
    coverage: Literal["complete", "partial"] = "partial" if excluded else "complete"

    def unavailable(reason: str) -> AllocationResult:
        return AllocationResult(
            "unavailable", ALLOCATION_METHOD, coverage, None, (), excluded, reason
        )

    if any(x.kind == "security" and (x.quantity or 0) < 0 for x in lines):
        return unavailable(SHORT_UNSUPPORTED)
    if any(x.kind == "cash" and (x.native_value or 0) < 0 for x in lines):
        return unavailable(LEVERAGE_UNSUPPORTED)
    known = [x for x in lines if x.reporting_value is not None]
    denominator = sum((x.reporting_value or Decimal(0) for x in known), Decimal(0))
    if denominator <= 0:
        return unavailable(NO_POSITIVE_VALUE)
    items = tuple(
        AllocationItem(
            kind=x.kind,
            account_id=x.account_id,
            instrument_id=x.instrument_id,
            symbol=x.symbol,
            native_currency=x.native_currency,
            market_value=x.reporting_value or Decimal(0),
            weight=ratio_round(divide(x.reporting_value or Decimal(0), denominator)),
        )
        for x in known
    )
    securities = sum(
        (x.reporting_value or Decimal(0) for x in known if x.kind == "security"), Decimal(0)
    )
    cash = denominator - securities
    return AllocationResult(
        "available",
        ALLOCATION_METHOD,
        coverage,
        denominator,
        items,
        excluded,
        securities_weight=ratio_round(divide(securities, denominator)),
        cash_weight=ratio_round(divide(cash, denominator)),
    )
