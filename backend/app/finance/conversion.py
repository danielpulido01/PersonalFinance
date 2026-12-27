"""Presentation FX for report values (blueprint 5.2; separate from book conversion).

* Same currency: factor 1, no rate.
* A flow posting reported in the workspace **book currency** uses its stored
  ``amount_book`` - the immutable rate recorded when it was booked (``fx_rate_id``).
* Anything else uses the **reference** rate as of the relevant date (the posting's effective
  date for flows, the report ``as_of`` for balances): latest observation on or before that
  date, labeled stale when older than ``stale_after_days``. A missing rate yields
  ``value=None`` and a reason, never zero.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from app.finance.envelope import Quality
from app.finance.inputs import PostingRow
from app.market_data.fx import FxObservation
from app.market_data.reference_fx import ReferenceFx


@dataclass(frozen=True, slots=True)
class Converted:
    value: Decimal | None
    quality: Quality
    rate_ids: tuple[uuid.UUID, ...] = ()
    rate_date: date | None = None
    reason: str | None = None
    pair: str | None = None


class PresentationFx:
    """Report conversion with the finance quality labels, over a fixed set of observations."""

    def __init__(self, observations: tuple[FxObservation, ...], stale_after_days: int) -> None:
        self._fx = ReferenceFx(observations, stale_after_days)

    def amount(self, value: Decimal, from_ccy: str, to_ccy: str, as_of: date) -> Converted:
        if from_ccy == to_ccy:
            return Converted(value, Quality.OK)
        result = self._fx.convert(value, from_ccy, to_ccy, as_of)
        if result.amount is None:
            return Converted(None, Quality.MISSING_FX, reason=str(result.missing), pair=result.pair)
        return Converted(
            result.amount,
            Quality.STALE_FX if result.is_stale else Quality.OK,
            rate_ids=result.observation_ids,
            rate_date=result.rate_date,
            reason="stale" if result.is_stale else None,
            pair=result.pair,
        )

    def posting(self, posting: PostingRow, sign: int, report_currency: str) -> Converted:
        """Convert ``sign * posting amount`` into the report currency (see module doc)."""
        native = sign * posting.amount_native
        if posting.currency == report_currency:
            return Converted(native, Quality.OK)
        if posting.book_currency == report_currency:
            ids = (posting.fx_rate_id,) if posting.fx_rate_id is not None else ()
            return Converted(sign * posting.amount_book, Quality.OK, rate_ids=ids)
        return self.amount(native, posting.currency, report_currency, posting.effective_date)
