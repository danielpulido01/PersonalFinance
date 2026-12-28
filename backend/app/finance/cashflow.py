"""Cash-flow report: income, consumption, fees, savings, transfers (blueprint section 6).

Definitions (report currency; see :mod:`app.finance.classify` for the posting classes):

* ``operating_income`` - credits to operating-income accounts/categories made positive.
  Opening balances, transfers and investment proceeds are never income; investment income
  (dividends, broker interest) is ``investment_income``; realized gains are separate
  (``realized_gain_loss``) and are not cash income.
* ``consumption`` = ``consumption_gross`` (expense debits) - ``refunds`` (expense credits).
  Card repayments, investment purchases and transfers are not expenses (they are balance-sheet
  legs). Suspense (uncategorized) activity is excluded and reported as ``unclassified_*``.
  Suspense is judged on its *net* per (account, currency, bucket): categorizing an import or
  confirming a transfer re-points the suspense leg by reversal + replacement, and the reversed
  original plus its reversal net to zero in the same bucket, so they do not make the report
  partial. Only a bucket with a non-zero net is ``unreconciled``; it makes the report, the
  ``unclassified_*`` totals, ``consumption`` (outflows) and ``household_savings`` ``partial``.
* ``fees`` and ``taxes`` are separate from consumption.
* ``eligible_income`` = operating + investment income.
* ``household_savings`` = eligible income - consumption - fees - taxes (negative allowed).
* ``savings_rate`` = savings / eligible income (4 dp); ``not_applicable`` when eligible income
  is zero or negative.
* Missing FX: one posting without a usable rate makes its whole item's ``reporting_amount``
  null (the known part of that item is dropped too, conservatively) and the totals partial.
* Accrual/card-booking effect: card purchases count as consumption on the purchase date; the
  later repayment is an internal transfer (``card_repayments``), never consumption.

The ``account`` filter keeps the entries that touch that account (e.g. "flows of my card").
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from pydantic import BaseModel, Field

from app.core.missing_inputs import (
    FinanceMissingFxRate,
    FinanceMissingInput,
    MissingClassification,
)
from app.core.money import DecimalStr
from app.finance.classify import UNCLASSIFIED_METRICS, Metric, classify
from app.finance.conversion import Converted, PresentationFx
from app.finance.envelope import (
    Quality,
    ReportEnvelope,
    ReportStatus,
    Total,
    TotalBuilder,
    TotalStatus,
    combine,
    manifest_hash,
)
from app.finance.inputs import FinanceSnapshot, PostingRow

RATE_QUANTUM = Decimal("0.0001")


class CashFlowItem(BaseModel):
    metric: Metric
    month: str = Field(description="YYYY-MM of the effective dates")
    account_id: uuid.UUID
    account_label: str
    category_id: uuid.UUID | None
    currency: str
    native_amount: DecimalStr = Field(description="Metric-positive amount in ``currency``.")
    reporting_amount: DecimalStr | None = Field(description="In report currency; null if unknown.")
    quality: Quality
    reason: str | None = None
    first_date: date
    last_date: date
    entry_ids: list[uuid.UUID]
    posting_ids: list[uuid.UUID]
    source_event_ids: list[uuid.UUID]
    rate_ids: list[uuid.UUID]
    rate_dates: list[date]


class MonthTotals(BaseModel):
    month: str
    totals: dict[str, Total]


class CashFlowReport(ReportEnvelope):
    start: date
    end: date
    account_id: uuid.UUID | None
    items: list[CashFlowItem]
    monthly: list[MonthTotals]


@dataclass
class _Group:
    metric: Metric
    month: str
    account_id: uuid.UUID
    category_id: uuid.UUID | None
    currency: str
    native: Decimal = Decimal(0)
    reporting: Decimal = Decimal(0)
    missing: bool = False
    stale: bool = False
    reasons: set[str] = field(default_factory=set)
    dates: list[date] = field(default_factory=list)
    entry_ids: set[uuid.UUID] = field(default_factory=set)
    posting_ids: list[uuid.UUID] = field(default_factory=list)
    source_ids: set[uuid.UUID] = field(default_factory=set)
    rate_ids: set[uuid.UUID] = field(default_factory=set)
    rate_dates: set[date] = field(default_factory=set)

    def add(self, posting: PostingRow, native: Decimal, conv: Converted) -> None:
        self.native += native
        if conv.value is None:
            self.missing = True
        else:
            self.reporting += conv.value
        if conv.quality is Quality.STALE_FX:
            self.stale = True
        if conv.reason:
            self.reasons.add(conv.reason)
        self.dates.append(posting.effective_date)
        self.entry_ids.add(posting.entry_id)
        self.posting_ids.append(posting.posting_id)
        self.source_ids.update(posting.source_event_ids)
        self.rate_ids.update(conv.rate_ids)
        if conv.rate_date is not None:
            self.rate_dates.add(conv.rate_date)

    def item(self, label: str, *, unreconciled: bool) -> CashFlowItem:
        if self.missing:
            quality = Quality.MISSING_FX
        elif unreconciled:
            quality = Quality.UNRECONCILED
        elif self.stale:
            quality = Quality.STALE_FX
        else:
            quality = Quality.OK
        return CashFlowItem(
            metric=self.metric,
            month=self.month,
            account_id=self.account_id,
            account_label=label,
            category_id=self.category_id,
            currency=self.currency,
            native_amount=self.native,
            reporting_amount=None if self.missing else self.reporting,
            quality=quality,
            reason=",".join(sorted(self.reasons)) or None,
            first_date=min(self.dates),
            last_date=max(self.dates),
            entry_ids=sorted(self.entry_ids),
            posting_ids=sorted(self.posting_ids),
            source_event_ids=sorted(self.source_ids),
            rate_ids=sorted(self.rate_ids),
            rate_dates=sorted(self.rate_dates),
        )


def _metric_total(items: list[CashFlowItem], metric: Metric) -> Total:
    builder = TotalBuilder()
    for item in items:
        if item.metric is metric:
            builder.add(item.reporting_amount, quality=item.quality)
    return builder.total()


def _unreconciled(items: list[CashFlowItem], metric: Metric) -> bool:
    return any(i.metric is metric and i.quality is Quality.UNRECONCILED for i in items)


def _mark_partial(total: Total, reason: str) -> Total:
    if total.status is TotalStatus.COMPLETE:
        return Total(value=total.value, status=TotalStatus.PARTIAL, reason=reason)
    return total


def compute_totals(items: list[CashFlowItem]) -> dict[str, Total]:
    """Report totals from items (also used per month for the monthly breakdown)."""
    t: dict[str, Total] = {m.value: _metric_total(items, m) for m in Metric}
    t["consumption_gross"] = t.pop(Metric.CONSUMPTION.value)
    consumption = combine((1, t["consumption_gross"]), (-1, t[Metric.REFUNDS.value]))
    out_open = _unreconciled(items, Metric.UNCLASSIFIED_OUTFLOWS)
    in_open = _unreconciled(items, Metric.UNCLASSIFIED_INFLOWS)
    if out_open:
        consumption = _mark_partial(consumption, "unreconciled_suspense")
    t["consumption"] = consumption
    eligible = combine(
        (1, t[Metric.OPERATING_INCOME.value]), (1, t[Metric.INVESTMENT_INCOME.value])
    )
    t["eligible_income"] = eligible
    savings = combine(
        (1, eligible),
        (-1, t["consumption"]),
        (-1, t[Metric.FEES.value]),
        (-1, t[Metric.TAXES.value]),
    )
    if out_open or in_open:
        savings = _mark_partial(savings, "unreconciled_suspense")
    t["household_savings"] = savings
    t["savings_rate"] = savings_rate(savings, eligible)
    return t


def savings_rate(savings: Total, eligible: Total) -> Total:
    if savings.value is None or eligible.value is None:
        return Total(value=None, status=TotalStatus.PARTIAL, reason="input_unknown")
    if eligible.value <= 0:
        return Total(
            value=None, status=TotalStatus.NOT_APPLICABLE, reason="eligible_income_not_positive"
        )
    rate = (savings.value / eligible.value).quantize(RATE_QUANTUM)
    partial = TotalStatus.PARTIAL in (savings.status, eligible.status)
    return Total(value=rate, status=TotalStatus.PARTIAL if partial else TotalStatus.COMPLETE)


def cash_flow_report(
    snapshot: FinanceSnapshot,
    *,
    start: date,
    end: date,
    report_currency: str,
    account_id: uuid.UUID | None = None,
) -> CashFlowReport:
    if start > end:
        raise ValueError("start_after_end")
    postings = [p for p in snapshot.postings if start <= p.effective_date <= end]
    if account_id is not None:
        touching = {p.entry_id for p in postings if p.account_id == account_id}
        postings = [p for p in postings if p.entry_id in touching]
    fx = PresentationFx(snapshot.fx, snapshot.stale_after_days)
    groups: dict[tuple[Metric, str, uuid.UUID, uuid.UUID | None, str], _Group] = {}
    missing: dict[tuple[str, str, date, date | None], int] = {}
    # (account, currency, metric) -> [net metric value, originals, reversals] for suspense legs.
    suspense: dict[tuple[uuid.UUID, str, Metric], list[Decimal]] = {}
    converted = missing_fx = stale_fx = 0
    for posting in sorted(postings, key=lambda p: (p.effective_date, str(p.posting_id))):
        account = snapshot.accounts[posting.account_id]
        found = classify(posting, account)
        if found is None:
            continue
        metric, sign = found
        conv = fx.posting(posting, sign, report_currency)
        pair = f"{posting.currency}/{report_currency}"
        if conv.value is None:
            missing_fx += 1
            key_m = (conv.reason or "missing", pair, posting.effective_date)
            missing[(*key_m, None)] = missing.get((*key_m, None), 0) + 1
        else:
            converted += 1
            if conv.quality is Quality.STALE_FX:
                stale_fx += 1
                key_s = ("stale", pair, posting.effective_date, conv.rate_date)
                missing[key_s] = missing.get(key_s, 0) + 1
        if metric in UNCLASSIFIED_METRICS:
            bucket = suspense.setdefault(
                (account.id, posting.currency, metric), [Decimal(0), Decimal(0), Decimal(0)]
            )
            bucket[0] += sign * posting.amount_native
            bucket[2 if posting.is_reversal else 1] += 1
        month = posting.effective_date.strftime("%Y-%m")
        gkey = (metric, month, account.id, posting.category_id, posting.currency)
        group = groups.get(gkey)
        if group is None:
            group = groups[gkey] = _Group(
                metric, month, account.id, posting.category_id, posting.currency
            )
        group.add(posting, sign * posting.amount_native, conv)

    # A reversed original and its reversal net to zero in the same bucket: only buckets with a
    # non-zero net are unreconciled, counted as originals not offset by a reversal.
    open_buckets = {key for key, (net, _, _) in suspense.items() if net != 0}
    unclassified_accounts: dict[uuid.UUID, int] = {}
    for key in open_buckets:
        _, originals, reversals = suspense[key]
        unclassified_accounts[key[0]] = unclassified_accounts.get(key[0], 0) + max(
            int(originals - reversals), 1
        )
    unclassified = sum(unclassified_accounts.values())
    items = [
        g.item(
            snapshot.accounts[g.account_id].label,
            unreconciled=g.native != 0 and (g.account_id, g.currency, g.metric) in open_buckets,
        )
        for g in sorted(
            groups.values(),
            key=lambda g: (
                g.month,
                g.metric.value,
                str(g.account_id),
                str(g.category_id),
                g.currency,
            ),
        )
    ]
    missing_inputs: list[FinanceMissingInput] = [
        FinanceMissingFxRate(
            kind="fx_rate",
            reason=reason,
            currency_pair=pair,
            date=day,
            rate_date=rate_day,
            count=count,
        )
        for (reason, pair, day, rate_day), count in sorted(
            missing.items(), key=lambda kv: (kv[0][2], kv[0][0], kv[0][1])
        )
    ]
    missing_inputs += [
        MissingClassification(
            kind="classification", reason="suspense_unreconciled", account_id=acc, count=count
        )
        for acc, count in sorted(unclassified_accounts.items(), key=lambda kv: str(kv[0]))
    ]
    months = sorted({i.month for i in items})
    monthly = [
        MonthTotals(month=m, totals=compute_totals([i for i in items if i.month == m]))
        for m in months
    ]
    partial = bool(missing_fx or stale_fx or unclassified)
    rate_ids = {r for i in items for r in i.rate_ids}
    return CashFlowReport(
        report="cash_flow",
        as_of=end,
        report_currency=report_currency,
        status=ReportStatus.PARTIAL if partial else ReportStatus.COMPLETE,
        data_coverage={
            "status": "partial" if partial else "complete",
            "postings_in_scope": len(postings),
            "postings_reported": converted + missing_fx,
            "postings_converted": converted,
            "postings_missing_fx": missing_fx,
            "postings_stale_fx": stale_fx,
            "postings_unclassified": unclassified,
            "stale_after_days": snapshot.stale_after_days,
        },
        missing_inputs=missing_inputs,
        input_manifest_hash=manifest_hash(
            report="cash_flow",
            params={
                "start": start.isoformat(),
                "end": end.isoformat(),
                "report_currency": report_currency,
                "account_id": str(account_id) if account_id else None,
                "book_currency": snapshot.book_currency,
                "stale_after_days": str(snapshot.stale_after_days),
            },
            posting_ids=[p.posting_id for p in postings],
            account_ids={p.account_id for p in postings},
            rate_ids=rate_ids,
            extra=snapshot.extra_manifest,
        ),
        totals=compute_totals(items),
        start=start,
        end=end,
        account_id=account_id,
        items=items,
        monthly=monthly,
    )
