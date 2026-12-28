"""What a portfolio valuation or performance covers, as returned by the API.

A valuation run stores its coverage as JSON (:class:`StoredValuationCoverage`). Those rows are never
rewritten, so reading one accepts every shape an earlier version wrote.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Mapping
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, Field

from app.core.missing_inputs import MissingPrice, ValuationMissingInput
from app.core.money import DecimalStr
from app.core.read_model import ReadModel

CoverageStatus = Literal["complete", "partial"]
MetricStatus = Literal["available", "unavailable"]


class ComparisonRead(ReadModel):
    status: Literal["matched", "discrepancy", "unverified"]
    as_of_date: dt.date
    reported: DecimalStr | None
    computed: DecimalStr | None
    difference: DecimalStr | None
    reason: str | None = None


class FlaggedLine(BaseModel):
    account_id: uuid.UUID
    instrument_id: uuid.UUID | None
    flag: str


class ValuationCoverage(BaseModel):
    policy_version: str
    status: CoverageStatus
    lines_total: int
    lines_valued: int
    lines_missing: int
    lines_stale: int
    known_total: DecimalStr
    known_holdings: DecimalStr
    known_cash: DecimalStr
    total: DecimalStr | None = Field(description="Null unless every line is valued")
    missing_inputs: list[ValuationMissingInput]
    stale_inputs: list[FlaggedLine]
    discrepancies: list[FlaggedLine]


class ValuationLineDetail(BaseModel):
    """The inputs one line of a stored run was valued with."""

    kind: Literal["security", "cash"]
    account_id: uuid.UUID
    instrument_id: uuid.UUID | None
    quantity: DecimalStr | None
    quantity_source: Literal["snapshot", "snapshot_rollforward", "ledger"] | None
    price: DecimalStr | None
    price_date: dt.date | None
    price_source: str | None
    price_id: uuid.UUID | None
    snapshot_id: uuid.UUID | None
    fx_rate: DecimalStr | None
    fx_rate_date: dt.date | None
    fx_observation_ids: list[uuid.UUID]
    flags: list[str]
    quantity_check: ComparisonRead | None
    value_check: ComparisonRead | None


class StoredMissingFxRate(BaseModel):
    kind: Literal["fx_rate"]
    currency_pair: str = Field(description="e.g. CRC/USD (from/to)")
    date: dt.date = Field(description="The day the rate was needed for")
    reason: str | None = Field(default=None, description="Absent in runs that did not record it")


def _current_shape(value: Any) -> Any:
    """Runs stored before #57 have ``fx`` with ``pair`` and ``as_of`` (the first also no reason)."""
    if not isinstance(value, Mapping) or value.get("kind") != "fx":
        return value
    renamed = {"pair": "currency_pair", "as_of": "date"}
    return {renamed.get(k, k): v for k, v in value.items()} | {"kind": "fx_rate"}


StoredMissingInput = Annotated[
    Annotated[MissingPrice | StoredMissingFxRate, Field(discriminator="kind")],
    BeforeValidator(_current_shape),
]


class StoredValuationCoverage(BaseModel):
    """The coverage stored with a run. What an old run did not store is absent (unknown, not 0)."""

    # Absent only if the route excludes unset fields (``response_model_exclude_unset``).
    policy_version: str | None = None
    status: CoverageStatus | None = None
    lines_total: int | None = None
    lines_valued: int | None = None
    lines_missing: int | None = None
    lines_stale: int | None = None
    known_total: DecimalStr | None = None
    known_holdings: DecimalStr | None = None
    known_cash: DecimalStr | None = None
    total: DecimalStr | None = None
    missing_inputs: list[StoredMissingInput] | None = None
    stale_inputs: list[FlaggedLine] | None = None
    discrepancies: list[FlaggedLine] | None = None
    lines: list[ValuationLineDetail] | None = None


class PerformanceCoverage(BaseModel):
    status: CoverageStatus
    start_valuation: CoverageStatus
    end_valuation: CoverageStatus
    start_value_reason: str | None
    end_value_reason: str | None
    external_flows: int
    external_flows_unknown: int
    flow_dates: int
    twr: MetricStatus
    twr_missing_dates: list[dt.date]
    allocation_coverage: CoverageStatus
    allocation_excluded_lines: int
    disposals: int
    disposals_known: int
    positions: int
    positions_with_known_unrealized: int
