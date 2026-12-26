"""Reporting classification of postings (blueprint section 3 journal patterns, section 6).

Flow reports only look at the *classifying* leg of each entry; the cash leg is the other side:

=========================  ==========================  =========================================
Posting on                 Class                       Metric (value is metric-positive)
=========================  ==========================  =========================================
Income (salary/other)      operating income            ``operating_income`` = -amount (credit)
Income investment_income   investment income           ``investment_income`` = -amount
Income/expense realized    realized gain/loss          ``realized_gain_loss`` = -amount
Expense consumption/other  consumption                 debit -> ``consumption`` (= amount),
                                                       credit -> ``refunds`` (= -amount)
Expense fees               fees (never consumption)    ``fees`` = amount
Expense taxes              taxes (never consumption)   ``taxes`` = amount
Expense/income rounding    FX rounding                 ``rounding`` = amount (excluded)
Suspense (asset)           unclassified/unreconciled   debit -> ``unclassified_outflows``,
                                                       credit -> ``unclassified_inflows``
Asset/liability in a       internal transfer           card debit -> ``card_repayments``,
``transfer`` entry                                     card credit -> ``card_cash_advances``,
                                                       asset credit -> ``transfers_out``,
                                                       asset debit -> ``transfers_in``
Broker security            asset exchange              debit -> ``investment_purchases``,
                                                       credit -> ``investment_disposals``
=========================  ==========================  =========================================

Opening-balance entries, equity, transfer clearing and other balance-sheet legs are not flows.
A confirmed category's flow group wins over the account subtype for income/expense postings.
"Debit"/"credit" means the direction of the *original* booking: a reversal posting lands in the
same bucket with the opposite sign, so corrections net out instead of inflating gross flows.
"""

from __future__ import annotations

from decimal import Decimal
from enum import StrEnum

from app.finance.inputs import AccountRef, PostingRow
from app.ledger.enums import AccountSubtype, AccountType, EntryType, FlowGroup


class Metric(StrEnum):
    OPERATING_INCOME = "operating_income"
    INVESTMENT_INCOME = "investment_income"
    REALIZED_GAIN_LOSS = "realized_gain_loss"
    CONSUMPTION = "consumption"
    REFUNDS = "refunds"
    FEES = "fees"
    TAXES = "taxes"
    ROUNDING = "rounding"
    TRANSFERS_OUT = "transfers_out"
    TRANSFERS_IN = "transfers_in"
    CARD_REPAYMENTS = "card_repayments"
    CARD_CASH_ADVANCES = "card_cash_advances"
    INVESTMENT_PURCHASES = "investment_purchases"
    INVESTMENT_DISPOSALS = "investment_disposals"
    UNCLASSIFIED_OUTFLOWS = "unclassified_outflows"
    UNCLASSIFIED_INFLOWS = "unclassified_inflows"


UNCLASSIFIED_METRICS = frozenset({Metric.UNCLASSIFIED_OUTFLOWS, Metric.UNCLASSIFIED_INFLOWS})

_GROUP_METRIC: dict[str, Metric] = {
    FlowGroup.INCOME: Metric.OPERATING_INCOME,
    FlowGroup.INVESTMENT_INCOME: Metric.INVESTMENT_INCOME,
    FlowGroup.CONSUMPTION: Metric.CONSUMPTION,
    FlowGroup.FEE: Metric.FEES,
    FlowGroup.TAX: Metric.TAXES,
}

#: Metrics whose value is ``-amount`` (credit-positive).
_CREDIT_POSITIVE = frozenset(
    {Metric.OPERATING_INCOME, Metric.INVESTMENT_INCOME, Metric.REALIZED_GAIN_LOSS}
)


def _pnl_metric(posting: PostingRow, account: AccountRef) -> Metric:
    subtype = account.subtype
    if subtype == AccountSubtype.ROUNDING:
        return Metric.ROUNDING
    if subtype == AccountSubtype.REALIZED_GAIN_LOSS:
        return Metric.REALIZED_GAIN_LOSS
    group = posting.category_flow_group
    if group in _GROUP_METRIC:
        return _GROUP_METRIC[group]
    if account.type == AccountType.INCOME:
        if subtype == AccountSubtype.INVESTMENT_INCOME:
            return Metric.INVESTMENT_INCOME
        return Metric.OPERATING_INCOME
    if subtype == AccountSubtype.FEES:
        return Metric.FEES
    if subtype == AccountSubtype.TAXES:
        return Metric.TAXES
    return Metric.CONSUMPTION


def classify(posting: PostingRow, account: AccountRef) -> tuple[Metric, int] | None:
    """``(metric, sign)`` with ``metric value = sign * amount``, or ``None`` if not a flow."""
    if posting.entry_kind == EntryType.OPENING_BALANCE:
        return None
    debit = posting.direction > 0
    if account.type in (AccountType.INCOME, AccountType.EXPENSE):
        metric = _pnl_metric(posting, account)
        if metric is Metric.CONSUMPTION and not debit:
            return Metric.REFUNDS, -1
        if metric is Metric.ROUNDING:
            return metric, 1
        return metric, (-1 if metric in _CREDIT_POSITIVE else 1)
    if account.type not in (AccountType.ASSET, AccountType.LIABILITY):
        return None
    if account.subtype == AccountSubtype.SUSPENSE:
        return (Metric.UNCLASSIFIED_OUTFLOWS, 1) if debit else (Metric.UNCLASSIFIED_INFLOWS, -1)
    if account.subtype == AccountSubtype.TRANSFER_CLEARING:
        return None
    if account.subtype == AccountSubtype.BROKER_SECURITY:
        return (Metric.INVESTMENT_PURCHASES, 1) if debit else (Metric.INVESTMENT_DISPOSALS, -1)
    if posting.entry_kind == EntryType.TRANSFER:
        if account.type == AccountType.LIABILITY:
            return (Metric.CARD_REPAYMENTS, 1) if debit else (Metric.CARD_CASH_ADVANCES, -1)
        return (Metric.TRANSFERS_IN, 1) if debit else (Metric.TRANSFERS_OUT, -1)
    return None


def metric_value(posting: PostingRow, sign: int) -> Decimal:
    return sign * posting.amount_native
