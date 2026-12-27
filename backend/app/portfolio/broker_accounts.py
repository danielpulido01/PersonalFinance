"""Broker accounts in the ledger, created on demand while a broker report is approved.

Per broker account alias there is one ``broker_cash`` and one ``broker_security`` account **per
currency** (labels never contain the raw account number). Income, gains, fees and taxes go to
shared system accounts.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.ledger.accounts import _system_account, suspense_account
from app.ledger.common import audit
from app.ledger.enums import AccountStatus, AccountSubtype, AccountType
from app.ledger.models import Account

#: ``BrokerCashEvent.kind`` values by the account on the other side.
INCOME_KINDS = {"dividend", "payment_in_lieu"}
TRANSFER_KINDS = {"deposit", "withdrawal"}


class BrokerApprovalError(AppError):
    pass


def _hex_letters(alias: str) -> str:
    """Alias hash digits as letters, so labels never look like account numbers."""
    return alias.removeprefix("ibkr-")[:8].translate(str.maketrans("0123456789", "ghijklmnop"))


class BrokerBook:
    """Get-or-create broker accounts per alias/currency and the shared system accounts."""

    def __init__(self, session: Session, workspace_id: uuid.UUID) -> None:
        self.session = session
        self.workspace_id = workspace_id
        self._cache: dict[tuple[str, str, str | None], Account] = {}

    def _broker_account(self, alias: str, subtype: AccountSubtype, currency: str) -> Account:
        key = (alias, subtype.value, currency)
        if key in self._cache:
            return self._cache[key]
        stmt = (
            select(Account)
            .where(
                Account.workspace_id == self.workspace_id,
                Account.institution_alias == alias,
                Account.subtype == subtype,
                Account.currency == currency,
                Account.status == AccountStatus.ACTIVE,
            )
            .order_by(Account.created_at, Account.id)
            .limit(1)
        )
        account = self.session.scalars(stmt).first()
        if account is None:
            role = "cash" if subtype == AccountSubtype.BROKER_CASH else "securities"
            label = f"IBKR {_hex_letters(alias)} {role} {currency}"
            try:
                with self.session.begin_nested():
                    account = Account(
                        workspace_id=self.workspace_id,
                        label=label,
                        institution_alias=alias,
                        type=AccountType.ASSET,
                        subtype=subtype,
                        currency=currency,
                        status=AccountStatus.ACTIVE,
                    )
                    self.session.add(account)
            except IntegrityError:
                raise BrokerApprovalError(
                    "account_label_exists",
                    "A broker account label is already used by another account.",
                    status_code=409,
                ) from None
            audit(
                self.session,
                self.workspace_id,
                "account.created",
                "account",
                account.id,
                actor="system",
            )
        self._cache[key] = account
        return account

    def cash(self, alias: str, currency: str) -> Account:
        return self._broker_account(alias, AccountSubtype.BROKER_CASH, currency)

    def security(self, alias: str, currency: str) -> Account:
        return self._broker_account(alias, AccountSubtype.BROKER_SECURITY, currency)

    def _system(self, type_: AccountType, subtype: AccountSubtype, label: str) -> Account:
        key = ("", subtype.value, type_.value)
        if key not in self._cache:
            self._cache[key] = _system_account(
                self.session,
                self.workspace_id,
                type=type_,
                subtype=subtype,
                label=label,
                currency=None,
            )
        return self._cache[key]

    def investment_income(self) -> Account:
        return self._system(
            AccountType.INCOME, AccountSubtype.INVESTMENT_INCOME, "Investment income"
        )

    def interest_income(self) -> Account:
        return self._system(AccountType.INCOME, AccountSubtype.INTEREST, "Interest income")

    def realized(self) -> Account:
        return self._system(
            AccountType.INCOME, AccountSubtype.REALIZED_GAIN_LOSS, "Realized gain/loss"
        )

    def fees(self) -> Account:
        return self._system(AccountType.EXPENSE, AccountSubtype.FEES, "Brokerage fees")

    def taxes(self) -> Account:
        return self._system(AccountType.EXPENSE, AccountSubtype.TAXES, "Withholding tax")

    def counter_for(self, kind: str, currency: str) -> Account:
        if kind in TRANSFER_KINDS:
            # Household transfer / external portfolio contribution. Confirming the transfer
            # matched with the bank side (``app.ledger.transfers``) replaces the suspense leg.
            return suspense_account(self.session, self.workspace_id, currency)
        if kind in INCOME_KINDS:
            return self.investment_income()
        if kind == "interest_received":
            return self.interest_income()
        if kind == "withholding_tax":
            return self.taxes()
        return self.fees()  # fee, interest_paid: fee expense, never consumption
