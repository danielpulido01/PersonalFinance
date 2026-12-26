"""Synthetic ledger fixtures: the blueprint's journal-pattern table as data (no real amounts)."""

from __future__ import annotations

from dataclasses import dataclass

from app.ledger.enums import AccountSubtype, AccountType, EntryType

#: key -> (label, type, subtype, currency). Labels are synthetic aliases.
CHART: dict[str, tuple[str, AccountType, AccountSubtype, str | None]] = {
    "cash": ("Synthetic bank cash USD", AccountType.ASSET, AccountSubtype.CHECKING, "USD"),
    "cash_crc": ("Synthetic bank cash CRC", AccountType.ASSET, AccountSubtype.CHECKING, "CRC"),
    "income": ("Synthetic salary income", AccountType.INCOME, AccountSubtype.SALARY, None),
    "expense": ("Synthetic consumption", AccountType.EXPENSE, AccountSubtype.CONSUMPTION, None),
    "card": ("Synthetic card USD", AccountType.LIABILITY, AccountSubtype.CREDIT_CARD, "USD"),
    "broker_cash": ("Synthetic broker cash", AccountType.ASSET, AccountSubtype.BROKER_CASH, "USD"),
    "security": (
        "Synthetic broker securities",
        AccountType.ASSET,
        AccountSubtype.BROKER_SECURITY,
        "USD",
    ),
    "fee": ("Synthetic brokerage fees", AccountType.EXPENSE, AccountSubtype.FEES, None),
    "invest_income": (
        "Synthetic investment income",
        AccountType.INCOME,
        AccountSubtype.INVESTMENT_INCOME,
        None,
    ),
    "opening": (
        "Synthetic opening equity",
        AccountType.EQUITY,
        AccountSubtype.OPENING_EQUITY,
        None,
    ),
    "rounding": ("Synthetic FX rounding", AccountType.EXPENSE, AccountSubtype.ROUNDING, None),
}


@dataclass(frozen=True)
class Pattern:
    name: str
    debit: str
    credit: str
    entry_type: str
    classification: str
    with_instrument: bool = False


#: Blueprint section 3 "Example journal patterns" (debit, credit, reporting classification).
PATTERNS: tuple[Pattern, ...] = (
    Pattern("salary", "cash", "income", EntryType.INCOME, "external income"),
    Pattern("card_purchase", "expense", "card", EntryType.STANDARD, "consumption"),
    Pattern("card_repayment", "card", "cash", EntryType.TRANSFER, "internal transfer"),
    Pattern("cash_to_brokerage", "broker_cash", "cash", EntryType.TRANSFER, "portfolio contrib."),
    Pattern("buy_security", "security", "broker_cash", EntryType.TRADE, "asset exchange", True),
    Pattern("brokerage_fee", "fee", "broker_cash", EntryType.FEE, "fee"),
    Pattern("cash_dividend", "broker_cash", "invest_income", EntryType.INCOME, "portfolio income"),
    Pattern("opening_cash", "cash", "opening", EntryType.OPENING_BALANCE, "opening balance"),
)
