"""The inputs a report needed and did not have, one type per ``kind``.

Shared by the finance reports, the portfolio valuation and the portfolio performance. Every report
lists its own union of kinds, so a client can tell them apart by ``kind`` and knows the fields of
each. The same gap has the same ``kind`` and field names everywhere: a missing or stale exchange
rate is always ``fx_rate`` with ``currency_pair`` and ``date``.

A field that does not apply to a kind is not part of it. ``kind`` has no default, because responses
that leave out unset fields would leave it out too.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Annotated, Literal

from pydantic import BaseModel, Field


class MissingFxRate(BaseModel):
    kind: Literal["fx_rate"]
    currency_pair: str = Field(description="e.g. CRC/USD (from/to)")
    date: dt.date = Field(description="The day the rate was needed for")
    reason: str


# --------------------------------------------------------------------------- finance reports


class FinanceMissingFxRate(MissingFxRate):
    account_id: uuid.UUID | None = None
    rate_date: dt.date | None = Field(default=None, description="Date of a stale rate.")
    count: int = Field(default=1, description="How many postings/items this affects.")


class _AccountGap(BaseModel):
    reason: str
    account_id: uuid.UUID
    date: dt.date | None = None
    count: int = Field(default=1, description="How many postings/items this affects.")


class MissingOpeningBalance(_AccountGap):
    kind: Literal["opening_balance"]


class MissingClassification(_AccountGap):
    kind: Literal["classification"]


class MissingMarketValue(_AccountGap):
    kind: Literal["market_value"]
    instrument_id: uuid.UUID | None = Field(
        default=None, description="The holding; null when the whole account has no value."
    )
    symbol: str | None = None
    price_date: dt.date | None = Field(default=None, description="Date of a stale price.")


FinanceMissingInput = Annotated[
    FinanceMissingFxRate | MissingOpeningBalance | MissingMarketValue | MissingClassification,
    Field(discriminator="kind"),
]

# --------------------------------------------------------------------------- portfolio valuation


class MissingPrice(BaseModel):
    kind: Literal["price"]
    instrument_id: uuid.UUID
    reason: str


ValuationMissingInput = Annotated[MissingPrice | MissingFxRate, Field(discriminator="kind")]


# --------------------------------------------------------------------------- portfolio performance


class PerformanceMissingPrice(MissingPrice):
    valuation: Literal["start", "end"]
    as_of: dt.date = Field(description="Date of that valuation")


class PerformanceMissingFxRate(MissingFxRate):
    valuation: Literal["start", "end"]


class MissingFlowAmount(BaseModel):
    kind: Literal["external_flow"]
    entry_id: uuid.UUID
    date: dt.date
    reason: str | None
    fx_reason: str | None = Field(
        default=None,
        exclude_if=lambda reason: reason is None,
        description="Why the rate is missing; only present when a rate is what is missing",
    )


class MissingTradeFxRate(BaseModel):
    kind: Literal["trade_fx"]
    pair: str
    date: dt.date
    reason: str


PerformanceMissingInput = Annotated[
    PerformanceMissingPrice | PerformanceMissingFxRate | MissingFlowAmount | MissingTradeFxRate,
    Field(discriminator="kind"),
]
