"""Deterministic annual comparable metrics from XBRL facts (blueprint 5.3).

Rules:

* **Explicit mapping.** Each metric lists its accepted US-GAAP tags in priority order. Only those
  tags are used (no silent substitution across incompatible definitions such as ``ProfitLoss``
  for ``NetIncomeLoss``). The tag behind every value is reported and a period whose tag differs
  from the previous available period is flagged ``definition_changed``.
* **Annual only.** A fact counts when it is a duration (start and end), from a 10-K/10-K/A,
  ``fp == "FY"``, in ``USD``, and its period spans 350-380 days (52/53-week years). Quarterly,
  YTD and instant facts are ignored. Q4 is never inferred.
* **Periods come from start/end dates**, not ``fy`` (a 10-K also carries prior-year
  comparatives tagged with the filing's ``fy``).
* **As-of cutoff:** only facts with ``filed <= as_of``.
* **Amendments are versions:** every distinct filed value of a period is kept, the original
  (earliest filed) and the latest known value are both reported, ``restated`` when they differ.
  Ties are broken by accession number, so the result is deterministic.
* **Tag priority before recency.** The highest-priority tag with a value wins the period. When a
  later filing reports the period only under another accepted tag of the same metric (e.g. a
  10-K/A that switched to ASC 606 revenue), the period is flagged
  ``newer_filing_under_other_tag`` so a possible restatement is not hidden.
* **Unknown is unavailable**, never zero; conflicting values inside a single filing make the
  period ``conflict`` (unavailable) instead of picking one.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from enum import StrEnum

ANNUAL_FORMS: frozenset[str] = frozenset({"10-K", "10-K/A"})
ANNUAL_MIN_DAYS = 350
ANNUAL_MAX_DAYS = 380
TAXONOMY = "us-gaap"
UNIT = "USD"


@dataclass(frozen=True)
class MetricDefinition:
    key: str
    label: str
    tags: tuple[str, ...]
    description: str
    taxonomy: str = TAXONOMY
    unit: str = UNIT


METRICS: dict[str, MetricDefinition] = {
    m.key: m
    for m in (
        MetricDefinition(
            key="revenue",
            label="Revenue",
            # Ordered: total revenues first, then ASC 606 contract revenue, then the pre-2018
            # SalesRevenueNet. Cost-of-revenue or segment tags are never used.
            tags=(
                "Revenues",
                "RevenueFromContractWithCustomerExcludingAssessedTax",
                "RevenueFromContractWithCustomerIncludingAssessedTax",
                "SalesRevenueNet",
            ),
            description="Total revenue for the fiscal year as reported in the 10-K.",
        ),
        MetricDefinition(
            key="net_income",
            label="Net income attributable to the parent",
            # ProfitLoss (includes noncontrolling interests) is a different definition: excluded.
            tags=("NetIncomeLoss",),
            description="Net income (loss) attributable to the parent.",
        ),
        MetricDefinition(
            key="operating_cash_flow",
            label="Net cash from operating activities",
            # The ...ContinuingOperations variant excludes discontinued operations: excluded.
            tags=("NetCashProvidedByUsedInOperatingActivities",),
            description="Net cash provided by (used in) operating activities.",
        ),
        MetricDefinition(
            key="capex",
            label="Capital expenditures (PP&E)",
            tags=("PaymentsToAcquirePropertyPlantAndEquipment",),
            description="Payments to acquire property, plant and equipment (reported positive).",
        ),
    )
}

ALL_METRIC_TAGS: frozenset[str] = frozenset(t for m in METRICS.values() for t in m.tags)


class ValueStatus(StrEnum):
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"
    CONFLICT = "conflict"


@dataclass(frozen=True)
class FactInput:
    """A stored fact joined with its filing's form."""

    taxonomy: str
    tag: str
    unit: str
    start: date | None
    end: date
    value: Decimal
    accession: str
    form: str
    filed: date
    fiscal_year: int | None
    fiscal_period: str | None
    fact_id: str | None = None
    source_url: str | None = None


@dataclass(frozen=True)
class FactVersion:
    value: Decimal
    tag: str
    accession: str
    form: str
    filed: date
    fact_id: str | None
    source_url: str | None


@dataclass(frozen=True)
class AnnualValue:
    period_start: date
    period_end: date
    status: ValueStatus
    tag: str | None = None
    value: Decimal | None = None
    original: FactVersion | None = None
    latest: FactVersion | None = None
    restated: bool = False
    versions: tuple[FactVersion, ...] = ()
    definition_changed: bool = False
    newer_filing_under_other_tag: bool = False
    reason: str | None = None


@dataclass(frozen=True)
class MetricSeries:
    metric: MetricDefinition
    status: ValueStatus
    values: tuple[AnnualValue, ...]
    reason: str | None = None


Period = tuple[date, date]


def is_annual(fact: FactInput) -> bool:
    if fact.start is None or fact.form not in ANNUAL_FORMS or fact.fiscal_period != "FY":
        return False
    return ANNUAL_MIN_DAYS <= (fact.end - fact.start).days <= ANNUAL_MAX_DAYS


def _eligible(facts: Iterable[FactInput], as_of: date | None) -> list[FactInput]:
    tags = ALL_METRIC_TAGS
    return [
        f
        for f in facts
        if f.taxonomy == TAXONOMY
        and f.unit == UNIT
        and f.tag in tags
        and is_annual(f)
        and (as_of is None or f.filed <= as_of)
    ]


def _version(f: FactInput) -> FactVersion:
    return FactVersion(
        value=f.value,
        tag=f.tag,
        accession=f.accession,
        form=f.form,
        filed=f.filed,
        fact_id=f.fact_id,
        source_url=f.source_url,
    )


def _select_period(
    metric: MetricDefinition, period: Period, by_tag: dict[str, list[FactInput]]
) -> AnnualValue:
    start, end = period
    for tag in metric.tags:
        candidates = by_tag.get(tag)
        if not candidates:
            continue
        by_accession: dict[str, set[Decimal]] = defaultdict(set)
        for f in candidates:
            by_accession[f.accession].add(f.value)
        if any(len(values) > 1 for values in by_accession.values()):
            return AnnualValue(
                start, end, ValueStatus.CONFLICT, tag=tag, reason="conflicting_values_in_filing"
            )
        unique: dict[str, FactInput] = {}
        for f in sorted(candidates, key=lambda f: (f.filed, f.accession, f.fact_id or "")):
            unique.setdefault(f.accession, f)
        versions = tuple(_version(f) for f in unique.values())
        original, latest = versions[0], versions[-1]
        newer_elsewhere = any(
            (f.filed, f.accession) > (latest.filed, latest.accession)
            for other in metric.tags
            if other != tag
            for f in by_tag.get(other, ())
        )
        return AnnualValue(
            start,
            end,
            ValueStatus.AVAILABLE,
            tag=tag,
            value=latest.value,
            original=original,
            latest=latest,
            restated=any(v.value != original.value for v in versions),
            versions=versions,
            newer_filing_under_other_tag=newer_elsewhere,
        )
    return AnnualValue(start, end, ValueStatus.UNAVAILABLE, reason="no_comparable_fact")


def annual_metrics(
    facts: Iterable[FactInput],
    *,
    metrics: Sequence[str] | None = None,
    as_of: date | None = None,
) -> list[MetricSeries]:
    """Annual series for each requested metric over the union of annual periods.

    A period present for one metric but not another is reported ``unavailable`` for the
    latter, so gaps are explicit.
    """
    keys = list(metrics) if metrics is not None else list(METRICS)
    eligible = _eligible(facts, as_of)
    grouped: dict[Period, dict[str, list[FactInput]]] = defaultdict(lambda: defaultdict(list))
    for f in eligible:
        assert f.start is not None  # noqa: S101 - guaranteed by is_annual
        grouped[(f.start, f.end)][f.tag].append(f)
    periods = sorted(grouped, key=lambda p: (p[1], p[0]))

    out: list[MetricSeries] = []
    for key in keys:
        metric = METRICS[key]
        if not periods:
            out.append(MetricSeries(metric, ValueStatus.UNAVAILABLE, (), reason="no_annual_facts"))
            continue
        values: list[AnnualValue] = []
        previous_tag: str | None = None
        for period in periods:
            value = _select_period(metric, period, grouped[period])
            if value.status is ValueStatus.AVAILABLE:
                if previous_tag is not None and value.tag != previous_tag:
                    value = replace(value, definition_changed=True)
                previous_tag = value.tag
            values.append(value)
        available = any(v.status is ValueStatus.AVAILABLE for v in values)
        out.append(
            MetricSeries(
                metric,
                ValueStatus.AVAILABLE if available else ValueStatus.UNAVAILABLE,
                tuple(values),
                reason=None if available else "no_comparable_fact",
            )
        )
    return out
