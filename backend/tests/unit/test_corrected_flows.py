"""Corrections (reversal + replacement) in the portfolio external flows (issue #34).

SYNTHETIC data only.
"""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal

from app.portfolio.analytics.flows import (
    EntryLeg,
    EntryLegs,
    FlowSummary,
    LegRole,
    classify_flows,
    flows_by_date,
    summarize_flows,
)

DAY, LATER = date(2026, 2, 10), date(2026, 2, 20)
BROKER, OTHER = uuid.UUID(int=1), uuid.UUID(int=2)


def entry(
    amount: str,
    day: date = DAY,
    *,
    role: LegRole = "portfolio_cash",
    counter: LegRole = "balance_sheet",
    reverses: EntryLegs | None = None,
) -> EntryLegs:
    value = Decimal(amount)
    return EntryLegs(
        uuid.uuid4(),
        day,
        (EntryLeg(BROKER, role, "USD", value), EntryLeg(OTHER, counter, "USD", -value)),
        reversal_of=reverses.entry_id if reverses else None,
    )


def summary(*entries: EntryLegs, currency: str = "USD") -> FlowSummary:
    return summarize_flows(classify_flows(entries, currency, [], fx_stale_after_days=5))


def totals(contributions: str, withdrawals: str, count: int) -> FlowSummary:
    c, w = Decimal(contributions), Decimal(withdrawals)
    return FlowSummary(c, w, c + w, count, 0)


def test_corrected_deposit_reports_like_an_uncorrected_one() -> None:
    original = entry("5000")
    corrected = (original, entry("-5000", reverses=original), entry("5000"))
    assert summary(original) == summary(*corrected) == totals("5000", "0", 1)
    flows = classify_flows(corrected, "USD", [], fx_stale_after_days=5)
    assert [(f.amount, f.direction) for f in flows] == [(Decimal(5000), "contribution")]


def test_corrected_withdrawal_reports_like_an_uncorrected_one() -> None:
    original = entry("-300")
    corrected = (original, entry("300", reverses=original), entry("-300"))
    assert summary(original) == summary(*corrected) == totals("0", "-300", 1)


def test_deposit_corrected_twice_counts_once() -> None:
    first = entry("5000")
    second = entry("4000")
    chain = (
        first,
        entry("-5000", reverses=first),
        second,
        entry("-4000", reverses=second),
        entry("4500"),
    )
    assert summary(*chain) == totals("4500", "0", 1)


def test_real_withdrawal_still_counts_next_to_a_corrected_deposit() -> None:
    original = entry("5000")
    entries = (original, entry("-5000", reverses=original), entry("5000"), entry("-5000"))
    assert summary(*entries) == totals("5000", "-5000", 2)


def test_deposit_reclassified_as_income_leaves_no_flow() -> None:
    original = entry("50")
    replacement = entry("50", counter="income_expense")
    assert summary(original, entry("-50", reverses=original), replacement) == totals("0", "0", 0)


def test_reversal_on_a_later_date_keeps_both_dated_flows() -> None:
    # The money really is in the ledger balance between the two dates, so returns need both.
    original = entry("5000")
    reversal = entry("-5000", LATER, reverses=original)
    flows = classify_flows((original, reversal, entry("5000")), "USD", [], fx_stale_after_days=5)
    assert flows_by_date(flows) == {DAY: Decimal(10000), LATER: Decimal(-5000)}
    assert {f.direction for f in flows} == {"contribution"}
    assert summarize_flows(flows) == totals("5000", "0", 1)


def test_reversal_of_an_entry_before_the_period_reduces_contributions() -> None:
    original = entry("5000", date(2026, 1, 10))
    assert summary(entry("-5000", reverses=original)) == totals("-5000", "0", 0)


def test_reversed_unknown_flow_no_longer_blocks_the_totals() -> None:
    in_kind = entry("100", role="portfolio_security")
    assert summary(in_kind).unknown == 1
    undone = entry("-100", role="portfolio_security", reverses=in_kind)
    assert summary(in_kind, undone, entry("70")) == totals("70", "0", 1)
    deposit = entry("100")  # no USD/CRC rate: unknown amount, but it nets to zero natively
    assert summary(deposit, currency="CRC").unknown == 1
    assert summary(deposit, entry("-100", reverses=deposit), currency="CRC").unknown == 0
