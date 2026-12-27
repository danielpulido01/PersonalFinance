"""Portfolio valuation as the net-worth report's :class:`~app.finance.networth.MarketValueSource`.

One value per security line of a :class:`~app.portfolio.valuation.ValuationResult`, in the
line's native currency: the report converts it like every other balance. A line without a price
is passed on with ``value=None`` and its reason, never dropped, because a report that does not
hear of a holding would look complete. The cash lines are left out on purpose: broker cash
enters net worth once, as the ledger balance of its own account.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date

from app.finance.networth import MarketValue
from app.portfolio.valuation import ValuationLine, ValuationResult


def _market_value(line: ValuationLine) -> MarketValue:
    price = line.price
    return MarketValue(
        account_id=line.account_id,
        value=line.native_value,
        currency=line.native_currency,
        price_date=price.price_date if price else None,
        price_ids=(price.price_id,) if price and price.price_id else (),
        stale=price.stale if price else False,
        instrument_id=line.instrument_id,
        symbol=line.symbol,
        reason=line.quality_reason if line.native_value is None else None,
    )


class ValuationMarketValues:
    """Adapter; only valid for the valuation's own date."""

    def __init__(self, valuation: ValuationResult) -> None:
        self._valuation = valuation
        self._values = tuple(_market_value(x) for x in valuation.lines if x.kind == "security")

    @property
    def manifest_hash(self) -> str:
        return self._valuation.input_manifest_hash

    @property
    def currencies(self) -> frozenset[str]:
        """Currencies the report needs rates for (they may appear nowhere in the ledger)."""
        return frozenset(v.currency for v in self._values)

    def market_values(self, as_of: date) -> Sequence[MarketValue]:
        if as_of != self._valuation.as_of:
            raise ValueError("valuation_date_mismatch")
        return self._values
