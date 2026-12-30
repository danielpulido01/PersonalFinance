"""Portfolio performance over ``(start, end]``: one pure function over versioned inputs.

:func:`compute_performance` combines the WI-16 valuations at ``start``, ``end`` and every
external-flow date with the classified flows and the FIFO replay into the blueprint report
shape (``as_of``, ``report_currency``, ``calculation_version``, coverage, missing inputs,
input manifest hash). Every metric carries its status, method label and, when unavailable, a
reason; nothing unknown is replaced by zero.

Value points: a valuation is usable for the gain when every line is valued; for exact TWR it
must also be *fresh* (no stale price/FX line), otherwise the value would not be a valuation at
that date. The reported status of a valuation is the one the holdings report gives, so a stale
one is ``partial`` and still has a value.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Literal

from app.core.missing_inputs import (
    MissingFlowAmount,
    MissingTradeFxRate,
    PerformanceMissingFxRate,
    PerformanceMissingInput,
    PerformanceMissingPrice,
)
from app.core.money import decimal_to_str
from app.market_data.fx import FxObservation
from app.market_data.staleness import DEFAULT_STALENESS, StalenessPolicy
from app.portfolio.analytics.allocation import AllocationResult, compute_allocation
from app.portfolio.analytics.common import CALCULATION_VERSION
from app.portfolio.analytics.fifo import (
    FifoResult,
    Key,
    RealizedSummary,
    TradeInput,
    UnrealizedSummary,
    realized_pnl,
    run_fifo,
    unrealized_pnl,
)
from app.portfolio.analytics.flows import (
    EntryLegs,
    ExternalFlow,
    FlowSummary,
    classify_flows,
    summarize_flows,
)
from app.portfolio.analytics.returns import (
    TOO_MANY_FLOW_DATES,
    VALUATION_MISSING_AT_FLOW,
    DietzResult,
    Metric,
    TwrResult,
    ValuePoint,
    absolute_gain,
    modified_dietz,
    time_weighted_return,
)
from app.portfolio.coverage import PerformanceCoverage
from app.portfolio.valuation import ValuationResult

VALUATION_PARTIAL = "valuation_partial"
VALUATION_STALE = "valuation_stale"


@dataclass(frozen=True, slots=True)
class PerformanceInputs:
    start: date
    end: date
    reporting_currency: str
    start_valuation: ValuationResult
    end_valuation: ValuationResult
    #: Valuations at external-flow dates strictly between start and end (end is reused).
    flow_valuations: Mapping[date, ValuationResult]
    entries: Sequence[EntryLegs]
    trades: Sequence[TradeInput]
    fx: Sequence[FxObservation]
    blocked_from: Mapping[Key, date] = field(default_factory=dict)
    stale: StalenessPolicy = DEFAULT_STALENESS
    #: The period has more flow dates than the gatherer values: exact TWR is not attempted.
    flow_dates_over_limit: bool = False


@dataclass(frozen=True, slots=True)
class PerformanceResult:
    start: date
    end: date
    reporting_currency: str
    start_point: ValuePoint
    end_point: ValuePoint
    start_valuation: ValuationResult
    end_valuation: ValuationResult
    flows: tuple[ExternalFlow, ...]
    flow_summary: FlowSummary
    gain: Metric
    twr: TwrResult
    modified_dietz: DietzResult
    allocation: AllocationResult
    realized: RealizedSummary
    unrealized: UnrealizedSummary
    fifo: FifoResult
    missing_inputs: tuple[PerformanceMissingInput, ...]
    input_manifest_hash: str
    calculation_version: str = CALCULATION_VERSION

    @property
    def status(self) -> Literal["complete", "partial"]:
        parts = (
            self.gain.status,
            self.twr.status,
            self.allocation.status,
            self.realized.status,
            self.unrealized.status,
        )
        complete = all(p == "available" for p in parts) and self.allocation.coverage == "complete"
        return "complete" if complete else "partial"

    def coverage(self) -> PerformanceCoverage:
        return PerformanceCoverage(
            status=self.status,
            start_valuation=self.start_valuation.status,
            end_valuation=self.end_valuation.status,
            start_value_reason=self.start_point.reason,
            end_value_reason=self.end_point.reason,
            external_flows=self.flow_summary.count,
            external_flows_unknown=self.flow_summary.unknown,
            flow_dates=len(
                [d for d in {f.flow_date for f in self.flows} if self.start < d <= self.end]
            ),
            twr=self.twr.status,
            twr_missing_dates=list(self.twr.missing_dates),
            allocation_coverage=self.allocation.coverage,
            allocation_excluded_lines=len(self.allocation.excluded),
            disposals=len(self.realized.disposals),
            disposals_known=self.realized.disposals_known,
            positions=len(self.unrealized.items),
            positions_with_known_unrealized=sum(
                1 for i in self.unrealized.items if i.unrealized is not None
            ),
        )


def value_point(result: ValuationResult, *, require_fresh: bool) -> ValuePoint:
    if not result.fully_valued:
        return ValuePoint(result.as_of, None, VALUATION_PARTIAL)
    if require_fresh and result.uses_stale_inputs:
        return ValuePoint(result.as_of, None, VALUATION_STALE)
    return ValuePoint(result.as_of, result.total)


def _missing(
    inputs: PerformanceInputs, flows: Sequence[ExternalFlow], fifo: FifoResult
) -> list[PerformanceMissingInput]:
    out: list[PerformanceMissingInput] = []
    out += _valuation_gaps("start", inputs.start_valuation)
    out += _valuation_gaps("end", inputs.end_valuation)
    out += [
        MissingFlowAmount(
            kind="external_flow",
            entry_id=f.entry_id,
            date=f.flow_date,
            reason=f.reason,
            fx_reason=f.fx_missing_reason,
        )
        for f in flows
        if f.amount is None
    ]
    out += [
        MissingTradeFxRate(kind="trade_fx", pair=pair, date=day, reason=reason)
        for day, pair, reason in fifo.fx_missing
    ]
    return out


def _valuation_gaps(
    which: Literal["start", "end"], valuation: ValuationResult
) -> list[PerformanceMissingInput]:
    return [
        PerformanceMissingPrice(
            kind="price",
            instrument_id=m.instrument_id,
            reason=m.reason,
            valuation=which,
            as_of=valuation.as_of,
        )
        if m.kind == "price"
        else PerformanceMissingFxRate(
            kind="fx_rate",
            currency_pair=m.currency_pair,
            date=m.date,
            reason=m.reason,
            valuation=which,
        )
        for m in valuation.missing_inputs
    ]


def manifest_hash(inputs: PerformanceInputs) -> str:
    payload = {
        "calculation_version": CALCULATION_VERSION,
        "start": inputs.start.isoformat(),
        "end": inputs.end.isoformat(),
        "reporting_currency": inputs.reporting_currency,
        "fx_stale_after_days": inputs.stale.fx_days,
        "valuations": sorted(
            [d.isoformat(), v.input_manifest_hash]
            for d, v in [
                (inputs.start, inputs.start_valuation),
                (inputs.end, inputs.end_valuation),
                *inputs.flow_valuations.items(),
            ]
        ),
        "entries": sorted(
            [
                str(e.entry_id),
                e.effective_date.isoformat(),
                str(e.reversal_of) if e.reversal_of else None,
                sorted(
                    [str(x.account_id), x.role, x.currency, decimal_to_str(x.amount)]
                    for x in e.legs
                ),
            ]
            for e in inputs.entries
        ),
        "trades": sorted(
            [
                str(t.id),
                str(t.account_id),
                str(t.instrument_id),
                t.trade_date.isoformat(),
                t.side,
                decimal_to_str(t.quantity),
                decimal_to_str(t.gross_amount),
                t.currency,
                decimal_to_str(t.commission),
                t.commission_currency,
            ]
            for t in inputs.trades
        ),
        "blocked": sorted(
            [str(a), str(i), d.isoformat()]
            for (a, i), d in inputs.blocked_from.items()
            if d <= inputs.end
        ),
        "fx": sorted({str(o.id) for o in inputs.fx if o.id is not None}),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


def compute_performance(inputs: PerformanceInputs) -> PerformanceResult:
    if inputs.start >= inputs.end:
        raise ValueError("start must be before end")
    flows = classify_flows(
        [e for e in inputs.entries if inputs.start < e.effective_date <= inputs.end],
        inputs.reporting_currency,
        inputs.fx,
        fx_stale_after_days=inputs.stale.fx_days,
    )
    start_point = value_point(inputs.start_valuation, require_fresh=False)
    end_point = value_point(inputs.end_valuation, require_fresh=False)
    fresh_points = {
        d: value_point(v, require_fresh=True) for d, v in inputs.flow_valuations.items()
    }
    twr = time_weighted_return(
        value_point(inputs.start_valuation, require_fresh=True),
        value_point(inputs.end_valuation, require_fresh=True),
        flows,
        fresh_points,
    )
    if inputs.flow_dates_over_limit and twr.reason == VALUATION_MISSING_AT_FLOW:
        twr = TwrResult("unavailable", None, reason=TOO_MANY_FLOW_DATES)
    fifo = run_fifo(
        [t for t in inputs.trades if t.trade_date <= inputs.end],
        inputs.reporting_currency,
        inputs.fx,
        blocked_from=inputs.blocked_from,
        end=inputs.end,
    )
    return PerformanceResult(
        start=inputs.start,
        end=inputs.end,
        reporting_currency=inputs.reporting_currency,
        start_point=start_point,
        end_point=end_point,
        start_valuation=inputs.start_valuation,
        end_valuation=inputs.end_valuation,
        flows=tuple(flows),
        flow_summary=summarize_flows(flows),
        gain=absolute_gain(start_point, end_point, flows),
        twr=twr,
        modified_dietz=modified_dietz(start_point, end_point, flows),
        allocation=compute_allocation(inputs.end_valuation.lines),
        realized=realized_pnl(fifo, inputs.start, inputs.end),
        unrealized=unrealized_pnl(fifo, inputs.end_valuation.lines),
        fifo=fifo,
        missing_inputs=tuple(_missing(inputs, flows, fifo)),
        input_manifest_hash=manifest_hash(inputs),
    )
