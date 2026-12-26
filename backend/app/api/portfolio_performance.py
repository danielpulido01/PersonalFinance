"""``GET /api/v1/portfolio/performance?start&end&currency`` (WI-17).

Read-only portfolio performance over ``(start, end]`` in the report currency: start/end values,
external flows, absolute gain, exact TWR (or N/A with a reason), the labeled Modified Dietz
approximation, allocation at ``end`` and economic FIFO realized/unrealized P&L. Every metric
carries ``status``, ``method`` and ``reason``; ``denominators`` lists what each ratio divides
by. Unknown values are ``null``, never zero. Policy: :mod:`app.portfolio.analytics`.
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field

from app.auth.deps import AppSettings, CurrentWorkspace
from app.core.db import DbSession
from app.core.errors import AppError
from app.core.money import SUPPORTED_CURRENCIES, DecimalStr, MoneyStr, decimal_to_str
from app.market_data.prices import DEFAULT_PRICE_STALE_AFTER_DAYS
from app.portfolio.analytics.fifo import FIFO_DISCLOSURE
from app.portfolio.analytics.performance import PerformanceResult
from app.portfolio.analytics.service import compute_portfolio_performance

router = APIRouter(prefix="/portfolio", tags=["portfolio"])

_Currency = Annotated[str, Query(pattern=r"^[A-Z]{3}$", examples=["USD"])]
_Stale = Annotated[int | None, Query(ge=0, le=366)]
MetricStatus = Literal["available", "unavailable"]


class ValuePointRead(BaseModel):
    date: date
    value: MoneyStr | None = Field(description="Null unless the valuation is complete")
    status: Literal["complete", "partial"]
    known_value: MoneyStr
    reason: str | None
    input_manifest_hash: str


class FlowRead(BaseModel):
    entry_id: uuid.UUID
    date: date
    direction: Literal["contribution", "withdrawal", "unknown"]
    amount: MoneyStr | None = Field(description="Report currency at the flow-date rate")
    native: list[dict[str, str]]
    reason: str | None
    fx_stale: bool


class FlowsRead(BaseModel):
    net_external_flows: MoneyStr | None
    contributions: MoneyStr | None
    withdrawals: MoneyStr | None
    count: int
    unknown: int
    items: list[FlowRead]


class PerformanceMetricRead(BaseModel):
    status: MetricStatus
    value: DecimalStr | None
    method: str
    reason: str | None = None


class SubPeriodRead(BaseModel):
    start: date
    end: date
    start_value: MoneyStr
    end_value: MoneyStr
    flow_at_end: MoneyStr
    period_return: DecimalStr | None


class TwrRead(PerformanceMetricRead):
    missing_dates: list[date]
    subperiods: list[SubPeriodRead]


class DietzRead(PerformanceMetricRead):
    is_approximation: bool
    disclosure: str
    numerator: MoneyStr | None
    denominator: MoneyStr | None


class AllocationItemRead(BaseModel):
    kind: Literal["security", "cash"]
    account_id: uuid.UUID
    instrument_id: uuid.UUID | None
    symbol: str | None
    native_currency: str
    market_value: MoneyStr
    weight: DecimalStr = Field(description="Fraction of the known positive value (0.25 = 25%)")


class AllocationRead(BaseModel):
    status: MetricStatus
    method: str
    reason: str | None
    coverage: Literal["complete", "partial"]
    as_of: date
    denominator: MoneyStr | None
    securities_weight: DecimalStr | None
    cash_weight: DecimalStr | None
    items: list[AllocationItemRead]
    excluded: list[dict[str, Any]]


class DisposalRead(BaseModel):
    trade_id: uuid.UUID
    account_id: uuid.UUID
    instrument_id: uuid.UUID
    trade_date: date
    quantity: DecimalStr
    net_proceeds: MoneyStr | None
    allocated_cost: MoneyStr | None
    realized: MoneyStr | None
    reason: str | None


class RealizedRead(PerformanceMetricRead):
    known_value: MoneyStr
    disposals_total: int
    disposals_known: int
    items: list[DisposalRead]


class UnrealizedItemRead(BaseModel):
    account_id: uuid.UUID
    instrument_id: uuid.UUID
    symbol: str | None
    quantity: DecimalStr | None
    lot_quantity: DecimalStr
    market_value: MoneyStr | None
    basis: MoneyStr | None
    unrealized: MoneyStr | None
    reason: str | None


class UnrealizedRead(PerformanceMetricRead):
    known_value: MoneyStr
    items: list[UnrealizedItemRead]


class PnlRead(BaseModel):
    disclosure: str
    realized: RealizedRead
    unrealized: UnrealizedRead


class DenominatorRead(BaseModel):
    metric: str
    description: str
    value: MoneyStr | None


class PerformanceRead(BaseModel):
    start: date
    end: date
    as_of: date
    report_currency: str
    calculation_version: str
    status: Literal["complete", "partial"]
    input_manifest_hash: str
    data_coverage: dict[str, Any]
    missing_inputs: list[dict[str, Any]]
    start_value: ValuePointRead
    end_value: ValuePointRead
    flows: FlowsRead
    absolute_gain: PerformanceMetricRead
    twr: TwrRead
    modified_dietz: DietzRead
    allocation: AllocationRead
    pnl: PnlRead
    denominators: list[DenominatorRead]


def _point(r: PerformanceResult, which: Literal["start", "end"]) -> ValuePointRead:
    point = r.start_point if which == "start" else r.end_point
    val = r.start_valuation if which == "start" else r.end_valuation
    return ValuePointRead(
        date=point.day,
        value=point.value,
        status=val.status,
        known_value=val.known_total,
        reason=point.reason,
        input_manifest_hash=val.input_manifest_hash,
    )


def to_read(r: PerformanceResult) -> PerformanceRead:
    twr, md, alloc = r.twr, r.modified_dietz, r.allocation
    realized, unrealized = r.realized, r.unrealized
    return PerformanceRead(
        start=r.start,
        end=r.end,
        as_of=r.end,
        report_currency=r.reporting_currency,
        calculation_version=r.calculation_version,
        status=r.status,
        input_manifest_hash=r.input_manifest_hash,
        data_coverage=r.coverage(),
        missing_inputs=list(r.missing_inputs),
        start_value=_point(r, "start"),
        end_value=_point(r, "end"),
        flows=FlowsRead(
            net_external_flows=r.flow_summary.net,
            contributions=r.flow_summary.contributions,
            withdrawals=r.flow_summary.withdrawals,
            count=r.flow_summary.count,
            unknown=r.flow_summary.unknown,
            items=[
                FlowRead(
                    entry_id=f.entry_id,
                    date=f.flow_date,
                    direction=f.direction,
                    amount=f.amount,
                    native=[{"currency": c, "amount": decimal_to_str(a)} for c, a in f.native],
                    reason=f.reason,
                    fx_stale=f.fx_stale,
                )
                for f in r.flows
            ],
        ),
        absolute_gain=PerformanceMetricRead(
            status=r.gain.status, value=r.gain.value, method=r.gain.method, reason=r.gain.reason
        ),
        twr=TwrRead(
            status=twr.status,
            value=twr.value,
            method=twr.method,
            reason=twr.reason,
            missing_dates=list(twr.missing_dates),
            subperiods=[
                SubPeriodRead(
                    start=s.start,
                    end=s.end,
                    start_value=s.start_value,
                    end_value=s.end_value,
                    flow_at_end=s.flow_at_end,
                    period_return=s.period_return,
                )
                for s in twr.subperiods
            ],
        ),
        modified_dietz=DietzRead(
            status=md.status,
            value=md.value,
            method=md.method,
            reason=md.reason,
            is_approximation=md.is_approximation,
            disclosure=md.disclosure,
            numerator=md.numerator,
            denominator=md.denominator,
        ),
        allocation=AllocationRead(
            status=alloc.status,
            method=alloc.method,
            reason=alloc.reason,
            coverage=alloc.coverage,
            as_of=r.end,
            denominator=alloc.denominator,
            securities_weight=alloc.securities_weight,
            cash_weight=alloc.cash_weight,
            items=[
                AllocationItemRead(
                    kind=i.kind,
                    account_id=i.account_id,
                    instrument_id=i.instrument_id,
                    symbol=i.symbol,
                    native_currency=i.native_currency,
                    market_value=i.market_value,
                    weight=i.weight,
                )
                for i in alloc.items
            ],
            excluded=[
                {
                    "kind": e.kind,
                    "account_id": str(e.account_id),
                    "instrument_id": str(e.instrument_id) if e.instrument_id else None,
                    "reason": e.reason,
                }
                for e in alloc.excluded
            ],
        ),
        pnl=PnlRead(
            disclosure=FIFO_DISCLOSURE,
            realized=RealizedRead(
                status=realized.status,
                value=realized.value,
                method=realized.method,
                reason=realized.reason,
                known_value=realized.known_value,
                disposals_total=len(realized.disposals),
                disposals_known=realized.disposals_known,
                items=[
                    DisposalRead(
                        trade_id=d.trade_id,
                        account_id=d.account_id,
                        instrument_id=d.instrument_id,
                        trade_date=d.trade_date,
                        quantity=d.quantity,
                        net_proceeds=d.net_proceeds,
                        allocated_cost=d.allocated_cost,
                        realized=d.realized,
                        reason=d.reason,
                    )
                    for d in realized.disposals
                ],
            ),
            unrealized=UnrealizedRead(
                status=unrealized.status,
                value=unrealized.value,
                method=unrealized.method,
                reason=unrealized.reason,
                known_value=unrealized.known_value,
                items=[
                    UnrealizedItemRead(
                        account_id=i.account_id,
                        instrument_id=i.instrument_id,
                        symbol=i.symbol,
                        quantity=i.quantity,
                        lot_quantity=i.lot_quantity,
                        market_value=i.market_value,
                        basis=i.basis,
                        unrealized=i.unrealized,
                        reason=i.reason,
                    )
                    for i in unrealized.items
                ],
            ),
        ),
        denominators=[
            DenominatorRead(
                metric="allocation",
                description="Sum of known positive market values at end (securities + cash)",
                value=alloc.denominator,
            ),
            DenominatorRead(
                metric="twr",
                description="Each sub-period divides by the post-flow value at its start",
                value=twr.subperiods[0].start_value if twr.subperiods else None,
            ),
            DenominatorRead(
                metric="modified_dietz",
                description="Start value + flows weighted by remaining days fraction",
                value=md.denominator,
            ),
        ],
    )


@router.get("/performance", operation_id="getPortfolioPerformance")
def get_performance(
    db: DbSession,
    workspace: CurrentWorkspace,
    settings: AppSettings,
    start: date,
    end: date,
    currency: _Currency,
    price_stale_after_days: _Stale = None,
    fx_stale_after_days: _Stale = None,
) -> PerformanceRead:
    if currency not in SUPPORTED_CURRENCIES:
        raise AppError(
            "unsupported_currency",
            "The report currency is not supported.",
            status_code=422,
            field="currency",
        )
    if start >= end:
        raise AppError(
            "invalid_period", "start must be before end.", status_code=422, field="start"
        )
    with db.begin():
        result = compute_portfolio_performance(
            db,
            workspace.id,
            start,
            end,
            currency,
            price_stale_after_days=DEFAULT_PRICE_STALE_AFTER_DAYS
            if price_stale_after_days is None
            else price_stale_after_days,
            fx_stale_after_days=settings.fx_stale_after_days
            if fx_stale_after_days is None
            else fx_stale_after_days,
        )
    return to_read(result)
