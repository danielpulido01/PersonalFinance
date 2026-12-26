"""Ledger enumerations (values are stored as VARCHAR; see ``app.core.base.str_enum``)."""

from __future__ import annotations

from enum import StrEnum


class AccountType(StrEnum):
    ASSET = "asset"
    LIABILITY = "liability"
    INCOME = "income"
    EXPENSE = "expense"
    EQUITY = "equity"


class AccountSubtype(StrEnum):
    """Open-ended account role. Stored without a DB CHECK so new subtypes need no migration."""

    CHECKING = "checking"
    SAVINGS = "savings"
    CASH = "cash"
    CREDIT_CARD = "credit_card"
    LOAN = "loan"
    BROKER_CASH = "broker_cash"
    BROKER_SECURITY = "broker_security"
    RECEIVABLE = "receivable"
    PAYABLE = "payable"
    OPENING_EQUITY = "opening_equity"
    SALARY = "salary"
    INTEREST = "interest"
    INVESTMENT_INCOME = "investment_income"
    REALIZED_GAIN_LOSS = "realized_gain_loss"
    CONSUMPTION = "consumption"
    FEES = "fees"
    TAXES = "taxes"
    ROUNDING = "rounding"
    SUSPENSE = "suspense"
    TRANSFER_CLEARING = "transfer_clearing"
    OTHER = "other"


#: Subtypes that are valid for each account type (application-level validation).
SUBTYPES_BY_TYPE: dict[AccountType, frozenset[AccountSubtype]] = {
    AccountType.ASSET: frozenset(
        {
            AccountSubtype.CHECKING,
            AccountSubtype.SAVINGS,
            AccountSubtype.CASH,
            AccountSubtype.BROKER_CASH,
            AccountSubtype.BROKER_SECURITY,
            AccountSubtype.RECEIVABLE,
            AccountSubtype.SUSPENSE,
            AccountSubtype.TRANSFER_CLEARING,
            AccountSubtype.OTHER,
        }
    ),
    AccountType.LIABILITY: frozenset(
        {
            AccountSubtype.CREDIT_CARD,
            AccountSubtype.LOAN,
            AccountSubtype.PAYABLE,
            AccountSubtype.SUSPENSE,
            AccountSubtype.OTHER,
        }
    ),
    AccountType.INCOME: frozenset(
        {
            AccountSubtype.SALARY,
            AccountSubtype.INTEREST,
            AccountSubtype.INVESTMENT_INCOME,
            AccountSubtype.REALIZED_GAIN_LOSS,
            AccountSubtype.ROUNDING,
            AccountSubtype.OTHER,
        }
    ),
    AccountType.EXPENSE: frozenset(
        {
            AccountSubtype.CONSUMPTION,
            AccountSubtype.FEES,
            AccountSubtype.TAXES,
            AccountSubtype.REALIZED_GAIN_LOSS,
            AccountSubtype.ROUNDING,
            AccountSubtype.OTHER,
        }
    ),
    AccountType.EQUITY: frozenset({AccountSubtype.OPENING_EQUITY, AccountSubtype.OTHER}),
}


class AccountStatus(StrEnum):
    ACTIVE = "active"
    CLOSED = "closed"


class EntryStatus(StrEnum):
    """Journal entry lifecycle: ``draft -> posted -> reversed``.

    Only drafts are mutable. ``posted -> reversed`` is the single allowed change to a posted
    entry (status only); corrections are a reversal entry plus a replacement entry.
    """

    DRAFT = "draft"
    POSTED = "posted"
    REVERSED = "reversed"


class EntryType(StrEnum):
    """Open-ended entry kind (no DB CHECK)."""

    STANDARD = "standard"
    OPENING_BALANCE = "opening_balance"
    TRANSFER = "transfer"
    TRADE = "trade"
    INCOME = "income"
    FEE = "fee"
    REVERSAL = "reversal"
    ADJUSTMENT = "adjustment"


class EntrySourceRole(StrEnum):
    PRIMARY = "primary"
    SPLIT = "split"
    COUNTERPART = "counterpart"


class FlowGroup(StrEnum):
    """Category flow group (no DB CHECK); drives report grouping and the category ledger leg."""

    INCOME = "income"
    INVESTMENT_INCOME = "investment_income"
    CONSUMPTION = "consumption"
    FEE = "fee"
    TAX = "tax"
    TRANSFER = "transfer"
    INVESTMENT = "investment"
    OTHER = "other"


class TransferMatchStatus(StrEnum):
    PROPOSED = "proposed"
    CONFIRMED = "confirmed"
    REJECTED = "rejected"


class TransferKind(StrEnum):
    """What an internal transfer is, from the owner's point of view (never consumption)."""

    CARD_REPAYMENT = "card_repayment"  # bank cash -> card liability
    CARD_CASH_ADVANCE = "card_cash_advance"  # card liability -> bank cash
    INTERNAL_TRANSFER = "internal_transfer"  # between owner cash accounts


def is_entry_mutable(status: EntryStatus) -> bool:
    return status is EntryStatus.DRAFT
