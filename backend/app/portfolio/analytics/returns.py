"""Absolute gain, exact TWR and the optional Modified Dietz approximation (blueprint 6). Pure.

Timing convention (used consistently, never mixed): **external flows happen at the end of
their day**. A valuation "as of d" includes every posting dated ``<= d``, so it is the
*post-flow* value of day ``d``; the *pre-flow* value of that day is ``V(d) - F(d)``.

* Absolute gain = ``V(end) - V(start) - net external flows`` over ``(start, end]``. It
  includes price change, income kept in the portfolio, fees and currency effects; a return
  cannot be inferred from it.
* Exact TWR: sub-periods are bounded by the flow dates ``start < d_1 < ... < d_n <= end``;
  ``r_i = (V(d_i) - F(d_i)) / V(d_{i-1}) - 1`` (``V(d_0) = V(start)``), the last sub-period ends at
  ``V(end)``; ``TWR = prod(1 + r_i) - 1``. It is **only** produced when a complete, non-stale
  valuation exists at start, end and every flow date and every flow amount is known; otherwise
  it is unavailable with a reason (no interpolation, no daily approximation).
* Modified Dietz (approximation, always labeled with :data:`MODIFIED_DIETZ_DISCLOSURE`):
  ``(V_end - V_start - sum F_i) / (V_start + sum w_i F_i)``, ``w_i = (end - d_i) / (end - start)``
  in calendar days (end-of-day flows earn nothing on their own day). A zero or negative
  denominator makes it unavailable.

Returns are decimal fractions rounded to :data:`~app.portfolio.analytics.common.RATIO_QUANTUM`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Final

from app.portfolio.analytics.common import Status, divide, multiply, ratio_round
from app.portfolio.analytics.flows import ExternalFlow, flows_by_date
from app.portfolio.lots import money_round

TWR_METHOD: Final = "twr_exact_end_of_day_flows"
MODIFIED_DIETZ_METHOD: Final = "modified_dietz_end_of_day_flows"
GAIN_METHOD: Final = "end_minus_start_minus_net_external_flows"
MODIFIED_DIETZ_DISCLOSURE: Final = (
    "Approximation: Modified Dietz weights each external flow by the fraction of calendar days "
    "remaining after its day (end-of-day convention) and assumes no valuation inside the "
    "period. It is not a time-weighted return and can differ materially when flows are large "
    "relative to the portfolio or markets move sharply."
)

# Reasons (stable codes).
START_VALUE_UNAVAILABLE: Final = "start_valuation_incomplete"
END_VALUE_UNAVAILABLE: Final = "end_valuation_incomplete"
FLOW_UNKNOWN: Final = "external_flow_unknown"
VALUATION_MISSING_AT_FLOW: Final = "valuation_missing_at_flow"
TOO_MANY_FLOW_DATES: Final = "too_many_flow_dates"
NON_POSITIVE_SUBPERIOD_START: Final = "non_positive_subperiod_start_value"
NON_POSITIVE_DENOMINATOR: Final = "non_positive_denominator"
EMPTY_PERIOD: Final = "empty_period"


@dataclass(frozen=True, slots=True)
class ValuePoint:
    """Portfolio value at the end of ``day`` in the reporting currency (``None``: unusable)."""

    day: date
    value: Decimal | None
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class Metric:
    status: Status
    value: Decimal | None
    method: str
    reason: str | None = None


def absolute_gain(start: ValuePoint, end: ValuePoint, flows: Sequence[ExternalFlow]) -> Metric:
    if start.value is None:
        return Metric("unavailable", None, GAIN_METHOD, START_VALUE_UNAVAILABLE)
    if end.value is None:
        return Metric("unavailable", None, GAIN_METHOD, END_VALUE_UNAVAILABLE)
    if any(f.amount is None for f in flows):
        return Metric("unavailable", None, GAIN_METHOD, FLOW_UNKNOWN)
    net = sum((f.amount for f in flows if f.amount is not None), Decimal(0))
    return Metric("available", end.value - start.value - net, GAIN_METHOD)


@dataclass(frozen=True, slots=True)
class SubPeriod:
    start: date
    end: date
    start_value: Decimal  # post-flow value at the start boundary
    end_value: Decimal  # pre-flow value at the end boundary
    flow_at_end: Decimal
    period_return: Decimal | None  # None: no capital in the sub-period (skipped)
    #: TWR from the first start to ``end``, compounded before rounding. None when
    #: ``period_return`` is: there is no return on that date to state.
    cumulative_return: Decimal | None


@dataclass(frozen=True, slots=True)
class TwrResult:
    status: Status
    value: Decimal | None
    method: str = TWR_METHOD
    reason: str | None = None
    subperiods: tuple[SubPeriod, ...] = ()
    missing_dates: tuple[date, ...] = field(default=())


def time_weighted_return(
    start: ValuePoint,
    end: ValuePoint,
    flows: Sequence[ExternalFlow],
    points: Mapping[date, ValuePoint],
) -> TwrResult:
    """Exact TWR; ``points`` holds the valuation at each flow date (see module docstring)."""
    if start.value is None:
        return TwrResult("unavailable", None, reason=START_VALUE_UNAVAILABLE)
    if end.value is None:
        return TwrResult("unavailable", None, reason=END_VALUE_UNAVAILABLE)
    by_date = flows_by_date([f for f in flows if start.day < f.flow_date <= end.day])
    if any(v is None for v in by_date.values()):
        return TwrResult("unavailable", None, reason=FLOW_UNKNOWN)
    missing = tuple(
        d
        for d in sorted(by_date)
        if d != end.day and (points.get(d) is None or points[d].value is None)
    )
    if missing:
        return TwrResult(
            "unavailable", None, reason=VALUATION_MISSING_AT_FLOW, missing_dates=missing
        )
    boundaries: list[tuple[date, Decimal, Decimal]] = []  # (day, post-flow value, flow)
    for d in sorted(by_date):
        flow = by_date[d] or Decimal(0)
        value = end.value if d == end.day else points[d].value
        if value is None:  # pragma: no cover - checked above
            raise ValueError("missing_point")
        boundaries.append((d, value, flow))
    if not boundaries or boundaries[-1][0] != end.day:
        boundaries.append((end.day, end.value, Decimal(0)))

    growth = Decimal(1)
    prev_day, prev_value = start.day, start.value
    subs: list[SubPeriod] = []
    for day, post_value, flow in boundaries:
        pre_value = post_value - flow
        if prev_value == 0 and pre_value == 0:
            r: Decimal | None = None  # nothing invested: the sub-period carries no return
        elif prev_value <= 0:
            return TwrResult("unavailable", None, reason=NON_POSITIVE_SUBPERIOD_START)
        else:
            r = divide(pre_value, prev_value) - 1
            growth = multiply(growth, 1 + r)
        subs.append(
            SubPeriod(
                prev_day,
                day,
                prev_value,
                pre_value,
                flow,
                ratio_round(r) if r is not None else None,
                ratio_round(growth - 1) if r is not None else None,
            )
        )
        prev_day, prev_value = day, post_value
    return TwrResult("available", ratio_round(growth - 1), subperiods=tuple(subs))


@dataclass(frozen=True, slots=True)
class DietzResult:
    status: Status
    value: Decimal | None
    method: str = MODIFIED_DIETZ_METHOD
    reason: str | None = None
    numerator: Decimal | None = None
    denominator: Decimal | None = None
    disclosure: str = MODIFIED_DIETZ_DISCLOSURE
    is_approximation: bool = True


def modified_dietz(
    start: ValuePoint, end: ValuePoint, flows: Sequence[ExternalFlow]
) -> DietzResult:
    if start.value is None:
        return DietzResult("unavailable", None, reason=START_VALUE_UNAVAILABLE)
    if end.value is None:
        return DietzResult("unavailable", None, reason=END_VALUE_UNAVAILABLE)
    days = (end.day - start.day).days
    if days <= 0:
        return DietzResult("unavailable", None, reason=EMPTY_PERIOD)
    inside = [f for f in flows if start.day < f.flow_date <= end.day]
    if any(f.amount is None for f in inside):
        return DietzResult("unavailable", None, reason=FLOW_UNKNOWN)
    total = sum((f.amount for f in inside if f.amount is not None), Decimal(0))
    weighted = sum(
        (
            divide(multiply(Decimal((end.day - f.flow_date).days), f.amount), Decimal(days))
            for f in inside
            if f.amount is not None
        ),
        Decimal(0),
    )
    numerator = end.value - start.value - total
    denominator = start.value + weighted
    if denominator <= 0:
        return DietzResult(
            "unavailable",
            None,
            reason=NON_POSITIVE_DENOMINATOR,
            numerator=numerator,
            denominator=denominator,
        )
    return DietzResult(
        "available",
        ratio_round(divide(numerator, denominator)),
        numerator=numerator,
        denominator=money_round(denominator),
    )
