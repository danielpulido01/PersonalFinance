"""Report envelope (blueprint section 6 "Financial reports") shared by every finance report.

``{as_of, report_currency, calculation_version, status, data_coverage, missing_inputs[],
input_manifest_hash, items[], totals}``. The models are plain Pydantic data: the pure report
functions build them and the API returns them unchanged (decimals serialize as strings).

Rules:

* A value that cannot be computed (missing FX rate, missing opening balance, no market value)
  is ``None`` with a ``reason`` - never zero.
* A total over items some of which are unknown or stale sums only the known values and is
  labeled ``partial``; the report ``status`` is ``partial`` whenever anything is missing, stale
  or unreconciled, and a partial report can never be presented as complete.
* ``input_manifest_hash`` is a SHA-256 over the calculation version, the parameters and the ids
  of every posting, account and rate observation the report used, so the same inputs always
  give the same hash and any new/changed input changes it.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import uuid
from collections.abc import Iterable, Mapping
from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Final, Literal

from pydantic import BaseModel, Field

from app.core.money import DecimalStr

#: Bump when a calculation/classification rule changes (results are not comparable across).
CALCULATION_VERSION: Final = "finance-v1"


class Quality(StrEnum):
    OK = "ok"
    STALE_FX = "stale_fx"
    MISSING_FX = "missing_fx"
    MISSING_OPENING_BALANCE = "missing_opening_balance"
    MARKET_VALUE_UNAVAILABLE = "market_value_unavailable"
    STALE_PRICE = "stale_price"
    UNRECONCILED = "unreconciled"
    IN_TRANSIT = "in_transit"


#: A known value of this quality still makes every total it enters partial.
PARTIAL_QUALITIES: Final = frozenset(
    {
        Quality.STALE_FX,
        Quality.STALE_PRICE,
        Quality.UNRECONCILED,
        Quality.MARKET_VALUE_UNAVAILABLE,
    }
)


class ReportStatus(StrEnum):
    COMPLETE = "complete"
    PARTIAL = "partial"


class TotalStatus(StrEnum):
    COMPLETE = "complete"
    PARTIAL = "partial"
    NOT_APPLICABLE = "not_applicable"


class MissingInput(BaseModel):
    kind: str = Field(description="fx_rate / opening_balance / market_value / classification")
    reason: str
    account_id: uuid.UUID | None = None
    currency_pair: str | None = Field(default=None, description="e.g. CRC/USD (from/to)")
    date: _dt.date | None = None
    rate_date: _dt.date | None = None
    instrument_id: uuid.UUID | None = Field(
        default=None, description="The holding, for kind market_value."
    )
    symbol: str | None = None
    price_date: _dt.date | None = Field(default=None, description="Date of a stale price.")
    count: int = Field(default=1, description="How many postings/items this affects.")


class Total(BaseModel):
    value: DecimalStr | None = Field(description="In report currency; null if unknown.")
    status: TotalStatus
    reason: str | None = None


class ReportEnvelope(BaseModel):
    report: Literal["cash_flow", "net_worth"]
    as_of: date
    report_currency: str
    calculation_version: str = CALCULATION_VERSION
    status: ReportStatus
    data_coverage: dict[str, int | str]
    missing_inputs: list[MissingInput]
    input_manifest_hash: str
    totals: dict[str, Total]


def manifest_hash(
    *,
    report: str,
    params: Mapping[str, str | None],
    posting_ids: Iterable[uuid.UUID],
    account_ids: Iterable[uuid.UUID],
    rate_ids: Iterable[uuid.UUID],
    extra: Mapping[str, str] | None = None,
) -> str:
    payload = {
        "calculation_version": CALCULATION_VERSION,
        "report": report,
        "params": dict(sorted(params.items())),
        "postings": sorted(str(i) for i in set(posting_ids)),
        "accounts": sorted(str(i) for i in set(account_ids)),
        "rates": sorted(str(i) for i in set(rate_ids)),
        "extra": dict(sorted((extra or {}).items())),
    }
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(blob).hexdigest()


class TotalBuilder:
    """Accumulates known values and remembers whether any contribution was unknown/stale."""

    __slots__ = ("_seen", "partial", "value")

    def __init__(self) -> None:
        self.value = Decimal(0)
        self.partial = False
        self._seen = False

    def add(self, value: Decimal | None, *, quality: Quality = Quality.OK) -> None:
        if value is None:
            self.partial = True
            return
        self._seen = True
        self.value += value
        if quality in PARTIAL_QUALITIES:
            self.partial = True

    def total(self) -> Total:
        if self.partial and not self._seen:
            return Total(value=None, status=TotalStatus.PARTIAL, reason="no_known_values")
        status = TotalStatus.PARTIAL if self.partial else TotalStatus.COMPLETE
        return Total(value=self.value, status=status)


def combine(*terms: tuple[int, Total]) -> Total:
    """Signed sum of totals; partial if any term is partial, unknown if any term is unknown."""
    value = Decimal(0)
    partial = False
    for sign, term in terms:
        if term.value is None:
            return Total(value=None, status=TotalStatus.PARTIAL, reason="input_unknown")
        value += sign * term.value
        partial = partial or term.status is TotalStatus.PARTIAL
    return Total(value=value, status=TotalStatus.PARTIAL if partial else TotalStatus.COMPLETE)
