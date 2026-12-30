"""Golden synthetic scenarios for the cash-flow and net-worth reports (pure, no DB).

Expected totals are computed by hand from the scenario in
``tests/support/finance_fixtures.py::golden_household`` (all amounts synthetic):

USD report, 2026-01-01..2026-02-28
  operating income   3000 + 3000                       = 6000
  investment income  10                                = 10
  consumption gross  120 + 80 = 200; refunds 30;  net  = 170
  fees 5; taxes 20
  eligible income    6000 + 10                         = 6010
  household savings  6010 - 170 - 5 - 20               = 5815
  savings rate       5815 / 6010                       = 0.9676
  transfers out      300 (card repayment) + 100 (USD->CRC) = 400
  transfers in       51000 CRC booked at 100 USD       = 100
  card repayments    300

CRC report (reference rate as of each posting date; latest on or before)
  salary    3000 x 500 (01-14) + 3000 x 510 (02-13 buy/sell midpoint) = 3,030,000
  invest    10 x 512 (02-23)                                            = 5,120
  purchases (120 + 80) x 502 (01-19) = 100,400; refund 30 x 503 = 15,090; net 85,310
  fees 5 x 510 = 2,550; taxes 20 x 512 = 10,240
  savings   3,035,120 - 85,310 - 2,550 - 10,240 = 2,937,020; rate 0.9677
  transfers out 300 x 503 + 100 x 510 = 201,900; in 51,000 (CRC native)

Net worth 2026-02-28, USD (CRC converted at 512, rate dated 02-23, 5 days old = fresh)
  bank USD     1000 + 3000 - 300 - 100 - 5 + 3000 - 20 = 6575
  bank CRC     551,000 / 512                           = 1076.171875
  broker cash  500 + 10                                = 510
  clearing     +100 USD, -51,000 CRC / 512 = -99.609375 (in transit)
  card         -200 - 120 - 80 + 30 + 300              = -70
  net worth    6575 + 1076.171875 + 510 + 100 - 99.609375 - 70 = 8091.5625
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

import pytest

from app.finance.cashflow import cash_flow_report
from app.finance.envelope import Quality, ReportStatus, TotalStatus
from app.finance.networth import MarketValue, NetWorthReport, net_worth_report
from app.ledger.enums import EntryType, FlowGroup
from tests.support.finance_fixtures import SnapshotBuilder, golden_household

D = Decimal
JAN1, FEB28 = date(2026, 1, 1), date(2026, 2, 28)


def _v(report: object, key: str) -> Decimal | None:
    total = report.totals[key]  # type: ignore[attr-defined]
    return total.value  # type: ignore[no-any-return]


# ----------------------------------------------------------------------------- cash flow


def test_golden_cash_flow_usd() -> None:
    report = cash_flow_report(
        golden_household().snapshot(), start=JAN1, end=FEB28, report_currency="USD"
    )
    assert report.status is ReportStatus.COMPLETE
    expected = {
        "operating_income": "6000",
        "investment_income": "10",
        "consumption_gross": "200",
        "refunds": "30",
        "consumption": "170",
        "fees": "5",
        "taxes": "20",
        "eligible_income": "6010",
        "household_savings": "5815",
        "savings_rate": "0.9676",
        "transfers_out": "400",
        "transfers_in": "100",
        "card_repayments": "300",
        "unclassified_outflows": None,
    }
    for key, value in expected.items():
        got = _v(report, key)
        if value is None:
            assert got == 0, key
        else:
            assert got == D(value), key
        assert report.totals[key].status is TotalStatus.COMPLETE, key
    assert report.missing_inputs == []
    assert report.data_coverage["postings_missing_fx"] == 0


def test_golden_cash_flow_crc_uses_rate_on_each_posting_date() -> None:
    report = cash_flow_report(
        golden_household().snapshot(), start=JAN1, end=FEB28, report_currency="CRC"
    )
    assert report.status is ReportStatus.COMPLETE, report.missing_inputs
    assert _v(report, "operating_income") == D("3030000")
    assert _v(report, "investment_income") == D("5120")
    assert _v(report, "consumption_gross") == D("100400")
    assert _v(report, "refunds") == D("15090")
    assert _v(report, "consumption") == D("85310")
    assert _v(report, "fees") == D("2550")
    assert _v(report, "taxes") == D("10240")
    assert _v(report, "household_savings") == D("2937020")
    assert _v(report, "savings_rate") == D("0.9677")
    assert _v(report, "transfers_out") == D("201900")
    assert _v(report, "transfers_in") == D("51000")
    # Provenance: the February salary used the buy/sell midpoint observations of 02-13.
    feb_salary = next(
        i for i in report.items if i.metric == "operating_income" and i.month == "2026-02"
    )
    assert feb_salary.rate_dates == [date(2026, 2, 13)]
    assert len(feb_salary.rate_ids) == 2
    assert feb_salary.entry_ids and feb_salary.source_event_ids and feb_salary.posting_ids


def test_monthly_breakdown() -> None:
    report = cash_flow_report(
        golden_household().snapshot(), start=JAN1, end=FEB28, report_currency="USD"
    )
    months = {m.month: m.totals for m in report.monthly}
    assert set(months) == {"2026-01", "2026-02"}
    assert months["2026-01"]["consumption"].value == D("170")
    assert months["2026-01"]["household_savings"].value == D("2830")
    assert months["2026-02"]["consumption"].value == D("0")
    assert months["2026-02"]["household_savings"].value == D("2985")  # 3010 - 5 - 20


def test_opening_balances_and_transfers_are_not_income_or_consumption() -> None:
    report = cash_flow_report(
        golden_household().snapshot(),
        start=date(2025, 12, 1),
        end=FEB28,
        report_currency="USD",
    )
    assert _v(report, "operating_income") == D("6000")  # openings (Dec 31) excluded
    metrics = {i.metric for i in report.items}
    assert "consumption" in metrics
    # Card repayment legs show up only as transfers.
    repayment = [i for i in report.items if i.metric == "card_repayments"]
    assert [i.native_amount for i in repayment] == [D("300")]


def test_suspense_is_excluded_and_reported_unreconciled() -> None:
    report = cash_flow_report(
        golden_household(with_suspense=True).snapshot(),
        start=JAN1,
        end=FEB28,
        report_currency="USD",
    )
    assert report.status is ReportStatus.PARTIAL
    assert _v(report, "consumption") == D("170")  # unchanged
    assert _v(report, "unclassified_outflows") == D("50")
    assert report.data_coverage["postings_unclassified"] == 1
    assert [m.kind for m in report.missing_inputs] == ["classification"]
    item = next(i for i in report.items if i.metric == "unclassified_outflows")
    assert item.quality is Quality.UNRECONCILED
    # A partial input never reads complete: unclassified, consumption and savings are partial.
    assert report.totals["unclassified_outflows"].status is TotalStatus.PARTIAL
    assert report.totals["consumption"].status is TotalStatus.PARTIAL
    assert report.totals["household_savings"].status is TotalStatus.PARTIAL
    assert report.totals["savings_rate"].status is TotalStatus.PARTIAL
    assert report.totals["operating_income"].status is TotalStatus.COMPLETE


def _suspense_then_recategorized(*, months_apart: bool = False) -> SnapshotBuilder:
    """Import booked to suspense, then re-pointed by reversal + replacement (WI-07/WI-08)."""
    b = SnapshotBuilder()
    b.opening("2026-03-01", "bank_usd", "1000", "USD")
    original = b.entry(
        "2026-03-02", EntryType.STANDARD, ("bank_usd", "-40", "USD"), ("suspense_usd", "40", "USD")
    )
    b.entry(
        "2026-04-02" if months_apart else "2026-03-02",
        EntryType.REVERSAL,
        ("bank_usd", "40", "USD"),
        ("suspense_usd", "-40", "USD"),
        reversal_of_kind=EntryType.STANDARD,
        reverses=original,
    )
    b.entry(
        "2026-03-02", EntryType.STANDARD, ("bank_usd", "-40", "USD"), ("consumption", "40", "USD")
    )
    return b


@pytest.mark.parametrize("months_apart", [False, True])
def test_recategorized_suspense_nets_out_and_report_is_complete(months_apart: bool) -> None:
    b = _suspense_then_recategorized(months_apart=months_apart)
    report = cash_flow_report(
        b.snapshot(), start=date(2026, 3, 1), end=date(2026, 4, 30), report_currency="USD"
    )
    assert report.status is ReportStatus.COMPLETE, report.missing_inputs
    assert report.missing_inputs == []
    assert report.data_coverage["postings_unclassified"] == 0
    assert _v(report, "consumption") == D("40")
    assert _v(report, "unclassified_outflows") == D("0")
    assert report.totals["unclassified_outflows"].status is TotalStatus.COMPLETE
    assert report.totals["consumption"].status is TotalStatus.COMPLETE
    assert all(i.quality is Quality.OK for i in report.items)
    for month in report.monthly:
        assert month.totals["unclassified_outflows"].status is TotalStatus.COMPLETE


def test_open_suspense_still_flagged_next_to_a_recategorized_one() -> None:
    b = _suspense_then_recategorized()
    b.entry(
        "2026-03-03", EntryType.STANDARD, ("bank_usd", "-25", "USD"), ("suspense_usd", "25", "USD")
    )
    # An uncategorized inflow of the same size must not cancel the open outflow.
    b.entry(
        "2026-03-04", EntryType.STANDARD, ("bank_usd", "25", "USD"), ("suspense_usd", "-25", "USD")
    )
    report = cash_flow_report(
        b.snapshot(), start=date(2026, 3, 1), end=date(2026, 3, 31), report_currency="USD"
    )
    assert report.status is ReportStatus.PARTIAL
    assert report.data_coverage["postings_unclassified"] == 2
    assert [(m.kind, m.reason, m.count) for m in report.missing_inputs] == [
        ("classification", "suspense_unreconciled", 2)
    ]
    assert _v(report, "unclassified_outflows") == D("25")
    assert _v(report, "unclassified_inflows") == D("25")
    flagged = [i for i in report.items if i.quality is Quality.UNRECONCILED]
    assert sorted(i.metric.value for i in flagged) == [
        "unclassified_inflows",
        "unclassified_outflows",
    ]


def test_account_filter_keeps_entries_touching_the_account() -> None:
    b = golden_household()
    report = cash_flow_report(
        b.snapshot(), start=JAN1, end=FEB28, report_currency="USD", account_id=b.id("card")
    )
    assert _v(report, "consumption") == D("170")
    assert _v(report, "operating_income") == D("0")
    assert _v(report, "card_repayments") == D("300")


def test_missing_fx_is_null_never_zero_and_partial() -> None:
    b = SnapshotBuilder()
    b.entry("2026-03-02", EntryType.INCOME, ("bank_usd", "100", "USD"), ("salary", "-100", "USD"))
    b.entry(
        "2026-03-03",
        EntryType.STANDARD,
        ("consumption", "5100", "CRC", "10"),
        ("bank_crc", "-5100", "CRC", "-10"),
    )
    report = cash_flow_report(
        b.snapshot(), start=date(2026, 3, 1), end=date(2026, 3, 31), report_currency="CRC"
    )
    assert report.status is ReportStatus.PARTIAL
    income = next(i for i in report.items if i.metric == "operating_income")
    assert income.reporting_amount is None
    assert income.quality is Quality.MISSING_FX
    assert income.reason == "no_observation"
    assert report.totals["operating_income"].value is None
    assert report.totals["consumption_gross"].value == D("5100")
    assert report.totals["household_savings"].value is None
    assert report.missing_inputs[0].kind == "fx_rate"
    assert report.missing_inputs[0].currency_pair == "USD/CRC"


def test_stale_rate_is_used_but_labeled_and_partial() -> None:
    b = SnapshotBuilder()
    b.rate("2026-03-01", "500")
    b.entry("2026-03-10", EntryType.INCOME, ("bank_usd", "100", "USD"), ("salary", "-100", "USD"))
    report = cash_flow_report(
        b.snapshot(), start=date(2026, 3, 1), end=date(2026, 3, 31), report_currency="CRC"
    )
    assert _v(report, "operating_income") == D("50000")
    assert report.totals["operating_income"].status is TotalStatus.PARTIAL
    assert report.status is ReportStatus.PARTIAL
    item = report.items[0]
    assert item.quality is Quality.STALE_FX
    assert report.missing_inputs[0].reason == "stale"
    assert report.missing_inputs[0].rate_date == date(2026, 3, 1)


def test_savings_rate_not_applicable_without_income_and_negative_savings() -> None:
    b = SnapshotBuilder()
    b.entry("2026-03-02", EntryType.STANDARD, ("consumption", "80", "USD"), ("card", "-80", "USD"))
    report = cash_flow_report(
        b.snapshot(), start=date(2026, 3, 1), end=date(2026, 3, 31), report_currency="USD"
    )
    assert _v(report, "household_savings") == D("-80")
    assert report.totals["savings_rate"].status is TotalStatus.NOT_APPLICABLE
    assert report.totals["savings_rate"].value is None

    b.entry("2026-03-05", EntryType.INCOME, ("bank_usd", "50", "USD"), ("salary", "-50", "USD"))
    report = cash_flow_report(
        b.snapshot(), start=date(2026, 3, 1), end=date(2026, 3, 31), report_currency="USD"
    )
    assert _v(report, "savings_rate") == D("-0.6000")  # negative savings allowed


def test_reversal_and_replacement_net_out() -> None:
    b = SnapshotBuilder()
    b.entry("2026-03-02", EntryType.STANDARD, ("consumption", "80", "USD"), ("card", "-80", "USD"))
    # Correction: reversal of the purchase, then replacement with the right amount.
    b.entry(
        "2026-03-04",
        EntryType.REVERSAL,
        ("consumption", "-80", "USD"),
        ("card", "80", "USD"),
        reversal_of_kind=EntryType.STANDARD,
    )
    b.entry("2026-03-02", EntryType.STANDARD, ("consumption", "60", "USD"), ("card", "-60", "USD"))
    report = cash_flow_report(
        b.snapshot(), start=date(2026, 3, 1), end=date(2026, 3, 31), report_currency="USD"
    )
    assert _v(report, "consumption_gross") == D("60")
    assert _v(report, "refunds") == D("0")


def test_category_flow_group_overrides_account_subtype() -> None:
    b = SnapshotBuilder()
    b.entry(
        "2026-03-02",
        EntryType.STANDARD,
        ("consumption", "15", "USD"),
        ("bank_usd", "-15", "USD"),
        flow_group=FlowGroup.FEE,
    )
    report = cash_flow_report(
        b.snapshot(), start=date(2026, 3, 1), end=date(2026, 3, 31), report_currency="USD"
    )
    assert _v(report, "fees") == D("15")
    assert _v(report, "consumption") == D("0")


def test_manifest_hash_is_deterministic_and_input_sensitive() -> None:
    b = golden_household()
    first = cash_flow_report(b.snapshot(), start=JAN1, end=FEB28, report_currency="USD")
    again = cash_flow_report(b.snapshot(), start=JAN1, end=FEB28, report_currency="USD")
    assert first.input_manifest_hash == again.input_manifest_hash
    assert len(first.input_manifest_hash) == 64
    b.entry("2026-02-27", EntryType.INCOME, ("bank_usd", "1", "USD"), ("salary", "-1", "USD"))
    changed = cash_flow_report(b.snapshot(), start=JAN1, end=FEB28, report_currency="USD")
    assert changed.input_manifest_hash != first.input_manifest_hash
    crc = cash_flow_report(b.snapshot(), start=JAN1, end=FEB28, report_currency="CRC")
    assert crc.input_manifest_hash != changed.input_manifest_hash


def test_start_after_end_rejected() -> None:
    with pytest.raises(ValueError, match="start_after_end"):
        cash_flow_report(SnapshotBuilder().snapshot(), start=FEB28, end=JAN1, report_currency="USD")


def test_report_serializes_decimals_as_strings() -> None:
    report = cash_flow_report(
        golden_household().snapshot(), start=JAN1, end=FEB28, report_currency="USD"
    )
    data = report.model_dump(mode="json")
    assert D(data["totals"]["operating_income"]["value"]) == D("6000")
    assert data["calculation_version"] == "finance-v2"
    assert isinstance(data["items"][0]["native_amount"], str)


# ----------------------------------------------------------------------------- net worth


def test_golden_net_worth_usd() -> None:
    b = golden_household()
    report = net_worth_report(b.snapshot(), as_of=FEB28, report_currency="USD")
    assert report.status is ReportStatus.COMPLETE, report.missing_inputs
    assert _v(report, "net_worth") == D("8091.5625")
    assert _v(report, "assets") == D("8161.5625")
    assert _v(report, "liabilities") == D("-70")
    assert _v(report, "debts") == D("-70")
    assert _v(report, "cash") == D("8161.171875")
    by_key = {(i.account_id, i.currency): i for i in report.items}
    crc = by_key[(b.id("bank_crc"), "CRC")]
    assert crc.native_balance == D("551000")
    assert crc.reporting_value == D("1076.171875")
    assert crc.rate_date == date(2026, 2, 23)
    assert crc.rate_ids
    assert crc.opening_anchor_date == date(2025, 12, 31)
    card = by_key[(b.id("card"), "USD")]
    assert card.section == "liabilities"
    assert card.native_balance == D("-70")
    clearing = by_key[(b.id("clearing_crc"), "CRC")]
    assert clearing.quality is Quality.IN_TRANSIT
    assert clearing.reporting_value == D("-99.609375")


def test_golden_net_worth_crc() -> None:
    report = net_worth_report(golden_household().snapshot(), as_of=FEB28, report_currency="CRC")
    # USD balances x 512: (6575 + 510 + 100 - 70) x 512 = 3,642,880; CRC 551,000 - 51,000.
    assert _v(report, "net_worth") == D("3642880") + D("500000")


def test_net_worth_as_of_earlier_date_uses_rate_known_then() -> None:
    b = golden_household()
    report = net_worth_report(b.snapshot(), as_of=date(2026, 1, 16), report_currency="USD")
    crc = next(i for i in report.items if i.account_id == b.id("bank_crc"))
    assert crc.rate_date == date(2026, 1, 14)
    assert crc.reporting_value == D("1000")  # 500000 / 500
    # bank USD 1000 + 3000; card -200; broker cash 500
    assert _v(report, "net_worth") == D("5300")


def test_negative_net_worth() -> None:
    b = SnapshotBuilder()
    b.opening("2026-01-01", "bank_usd", "100", "USD")
    b.opening("2026-01-01", "loan", "-5000", "USD")
    report = net_worth_report(b.snapshot(), as_of=date(2026, 1, 31), report_currency="USD")
    assert report.status is ReportStatus.COMPLETE
    assert _v(report, "net_worth") == D("-4900")
    assert _v(report, "debts") == D("-5000")


def test_missing_opening_balance_marks_incomplete() -> None:
    b = SnapshotBuilder()
    b.opening("2026-01-01", "bank_usd", "100", "USD")
    b.entry("2026-01-05", EntryType.INCOME, ("broker_cash", "10", "USD"), ("salary", "-10", "USD"))
    report = net_worth_report(b.snapshot(), as_of=date(2026, 1, 31), report_currency="USD")
    assert report.status is ReportStatus.PARTIAL
    broker = next(i for i in report.items if i.account_id == b.id("broker_cash"))
    assert broker.quality is Quality.MISSING_OPENING_BALANCE
    assert broker.reporting_value is None
    assert broker.native_balance is None
    assert broker.movement_sum == D("10")
    assert _v(report, "net_worth") == D("100")
    assert report.totals["net_worth"].status is TotalStatus.PARTIAL
    assert report.missing_inputs[0].kind == "opening_balance"


def test_corrected_opening_balance_anchor_is_the_replacement() -> None:
    b = SnapshotBuilder()
    # Snapshot order is arbitrary: the replacement is seen before the reversed original here.
    replacement = b.entry(
        "2026-01-01",
        EntryType.OPENING_BALANCE,
        ("bank_usd", "120", "USD"),
        ("opening", "-120", "USD"),
    )
    first = b.entry(
        "2026-01-01",
        EntryType.OPENING_BALANCE,
        ("bank_usd", "100", "USD"),
        ("opening", "-100", "USD"),
    )
    b.entry(
        "2026-01-01",
        EntryType.REVERSAL,
        ("bank_usd", "-100", "USD"),
        ("opening", "100", "USD"),
        reversal_of_kind=EntryType.OPENING_BALANCE,
        reverses=first,
    )
    report = net_worth_report(b.snapshot(), as_of=date(2026, 1, 31), report_currency="USD")
    assert report.status is ReportStatus.COMPLETE
    bank = next(i for i in report.items if i.account_id == b.id("bank_usd"))
    assert bank.opening_anchor_entry_id == replacement
    assert bank.native_balance == D("120")


def test_missing_and_stale_fx_in_net_worth() -> None:
    b = SnapshotBuilder()
    b.opening("2026-01-01", "bank_usd", "100", "USD")
    b.opening("2026-01-01", "bank_crc", "51000", "CRC", book="100")
    missing = net_worth_report(b.snapshot(), as_of=date(2026, 1, 31), report_currency="USD")
    crc = next(i for i in missing.items if i.account_id == b.id("bank_crc"))
    assert crc.reporting_value is None and crc.quality is Quality.MISSING_FX
    assert _v(missing, "net_worth") == D("100")
    assert missing.totals["net_worth"].status is TotalStatus.PARTIAL

    b.rate("2026-01-20", "510")
    stale = net_worth_report(b.snapshot(), as_of=date(2026, 1, 31), report_currency="USD")
    crc = next(i for i in stale.items if i.account_id == b.id("bank_crc"))
    assert crc.quality is Quality.STALE_FX
    assert crc.reporting_value == D("100")
    assert stale.status is ReportStatus.PARTIAL
    assert stale.missing_inputs[0].reason == "stale"


@dataclass
class Marks:
    values: Sequence[MarketValue]
    manifest_hash: str = "synthetic"

    def market_values(self, as_of: date) -> Sequence[MarketValue]:
        return self.values


def _marked(b: SnapshotBuilder, *values: MarketValue, currency: str = "USD") -> NetWorthReport:
    return net_worth_report(
        b.snapshot(),
        as_of=date(2026, 1, 31),
        report_currency=currency,
        market_values=Marks(values),
    )


def _broker_book() -> SnapshotBuilder:
    """400 USD of broker cash and a security bought for 600 USD."""
    b = SnapshotBuilder()
    b.opening("2026-01-01", "broker_cash", "1000", "USD")
    legs = (("securities", "600", "USD"), ("broker_cash", "-600", "USD"))
    b.entry("2026-01-10", EntryType.TRADE, *legs)
    return b


def test_brokerage_carrying_value_excluded_until_market_values() -> None:
    b = SnapshotBuilder()
    b.opening("2026-01-01", "broker_cash", "1000", "USD")
    b.entry(
        "2026-01-10",
        EntryType.TRADE,
        ("securities", "600", "USD"),
        ("broker_cash", "-600", "USD"),
    )
    report = net_worth_report(b.snapshot(), as_of=date(2026, 1, 31), report_currency="USD")
    sec = next(i for i in report.items if i.account_id == b.id("securities"))
    assert sec.quality is Quality.MARKET_VALUE_UNAVAILABLE
    assert sec.carrying_value == D("600") and not sec.included_in_total
    assert _v(report, "net_worth") == D("400")  # broker cash only, once
    assert report.status is ReportStatus.PARTIAL

    marked = _marked(b, MarketValue(b.id("securities"), D("650"), "USD", date(2026, 1, 30)))
    assert marked.status is ReportStatus.COMPLETE
    assert _v(marked, "net_worth") == D("1050")
    assert _v(marked, "investments") == D("650")
    sec = next(i for i in marked.items if i.account_id == b.id("securities"))
    assert sec.carrying_value == D("600") and sec.reporting_value == D("650")


def test_unpriced_holdings_are_missing_next_to_priced_ones() -> None:
    b = _broker_book()
    sec, day = b.id("securities"), date(2026, 1, 30)
    unpriced = [
        MarketValue(sec, None, "USD", instrument_id=uuid.uuid4(), symbol=f"SYN{n}", reason=reason)
        for n, reason in enumerate(["price_missing", "price_only_future"])
    ]
    report = _marked(
        b, MarketValue(sec, D("650"), "USD", day), MarketValue(sec, D("50"), "USD", day), *unpriced
    )
    assert report.status is ReportStatus.PARTIAL
    total = report.totals["net_worth"]
    assert (total.value, total.status) == (D("1100"), TotalStatus.PARTIAL)  # 400 + 700
    assert report.totals["investments"].status is TotalStatus.PARTIAL
    (item,) = [i for i in report.items if i.account_id == sec]
    assert item.quality is Quality.MARKET_VALUE_UNAVAILABLE
    assert (item.reporting_value, item.reason) == (D("700"), "some_holdings_unpriced")
    assert [(m.kind, m.reason, m.instrument_id, m.symbol) for m in report.missing_inputs] == [
        ("market_value", v.reason, v.instrument_id, v.symbol) for v in unpriced
    ]


def test_stale_price_and_stale_rate_are_both_reported() -> None:
    b = _broker_book()
    b.rate("2026-01-20", "500")
    sec = b.id("securities")
    old, fresh = date(2026, 1, 5), date(2026, 1, 30)
    usd = _marked(
        b,
        MarketValue(sec, D("10"), "USD", fresh),
        MarketValue(sec, D("650"), "USD", old, symbol="SYN", stale=True),
    )
    (item,) = [i for i in usd.items if i.account_id == sec]
    assert (item.quality, item.reason) == (Quality.STALE_PRICE, "stale_price")
    assert item.price_date == old  # the oldest price in the sum
    assert usd.totals["net_worth"].status is TotalStatus.PARTIAL
    (missing,) = usd.missing_inputs
    assert (missing.kind, missing.reason, missing.price_date) == (
        "market_value",
        "stale_price",
        old,
    )

    crc = _marked(b, MarketValue(sec, D("650"), "USD", old, stale=True), currency="CRC")
    (item,) = [i for i in crc.items if i.account_id == sec]
    assert item.quality is Quality.STALE_PRICE and item.reporting_value == D("325000")
    assert [(m.kind, m.reason) for m in crc.missing_inputs if m.account_id == sec] == [
        ("market_value", "stale_price"),
        ("fx_rate", "stale"),
    ]


def test_net_worth_without_a_line_for_a_security_account() -> None:
    """Carrying value without a holding is unexplained; without either, all was sold."""
    b = _broker_book()
    report = _marked(b)
    assert report.status is ReportStatus.PARTIAL
    assert [m.reason for m in report.missing_inputs] == ["market_value_unavailable"]
    legs = (("broker_cash", "600", "USD"), ("securities", "-600", "USD"))
    b.entry("2026-01-20", EntryType.TRADE, *legs)
    sold = _marked(b)
    assert sold.status is ReportStatus.COMPLETE
    assert (_v(sold, "investments"), _v(sold, "net_worth")) == (D("0"), D("1000"))
    # Without a source nobody knows that nothing is held.
    unknown = net_worth_report(b.snapshot(), as_of=date(2026, 1, 31), report_currency="USD")
    assert unknown.status is ReportStatus.PARTIAL


def test_net_worth_manifest_covers_the_market_values() -> None:
    b = _broker_book()
    hashes = {
        net_worth_report(
            b.snapshot(), as_of=date(2026, 1, 31), report_currency="USD", market_values=source
        ).input_manifest_hash
        for source in (None, Marks((), "synthetic-a"), Marks((), "synthetic-b"))
    }
    assert len(hashes) == 3


def test_suspense_balance_flags_net_worth_partial() -> None:
    b = golden_household(with_suspense=True)
    report = net_worth_report(b.snapshot(), as_of=FEB28, report_currency="USD")
    assert report.status is ReportStatus.PARTIAL
    # The 50 moved to suspense is still counted (ledger-consistent) but flagged.
    assert _v(report, "net_worth") == D("8091.5625")
    item = next(i for i in report.items if i.account_id == b.id("suspense_usd"))
    assert item.quality is Quality.UNRECONCILED
    assert report.totals["net_worth"].status is TotalStatus.PARTIAL
