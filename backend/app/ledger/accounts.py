"""Ledger accounts: the owner's accounts and the workspace system accounts.

Every function runs inside the caller's transaction and never commits.
"""

from __future__ import annotations

import re
import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.audit import audit
from app.core.errors import violated_constraint
from app.core.models import Currency
from app.ledger.common import _conflict
from app.ledger.domain import LedgerError
from app.ledger.enums import SUBTYPES_BY_TYPE, AccountStatus, AccountSubtype, AccountType
from app.ledger.models import Account

#: A run of 6+ digits looks like an account/card number; labels must be aliases.
_ACCOUNT_NUMBER_LIKE = re.compile(r"\d[\d \-]{4,}\d")
OPENING_EQUITY_LABEL = "Opening balance equity"
ROUNDING_LABEL = "FX rounding"
CASH_SUBTYPES = frozenset(
    {
        AccountSubtype.CHECKING,
        AccountSubtype.SAVINGS,
        AccountSubtype.CASH,
        AccountSubtype.CREDIT_CARD,
        AccountSubtype.BROKER_CASH,
    }
)


def suspense_label(currency: str) -> str:
    return f"Review suspense {currency}"


def transfer_clearing_label(currency: str) -> str:
    return f"Transfers in transit {currency}"


def validate_account_label(label: str) -> str:
    cleaned = label.strip()
    if not cleaned:
        raise LedgerError("blank_label", "Account label must not be blank.", field="label")
    if _ACCOUNT_NUMBER_LIKE.search(cleaned):
        raise LedgerError(
            "label_looks_like_account_number",
            "Use an alias, not an account or card number.",
            field="label",
        )
    return cleaned


def _label_exists() -> LedgerError:
    return _conflict("account_label_exists", "An account with this label already exists.")


def create_account(
    session: Session,
    workspace_id: uuid.UUID,
    *,
    label: str,
    type: AccountType,
    subtype: str,
    currency: str | None,
    institution_alias: str | None = None,
    actor: str = "owner",
) -> Account:
    """Create an account (flush only). Labels are aliases; cash accounts need a currency."""
    label = validate_account_label(label)
    if institution_alias is not None:
        institution_alias = validate_account_label(institution_alias)
    try:
        sub = AccountSubtype(subtype)
    except ValueError:
        raise LedgerError("invalid_subtype", "Unknown account subtype.", field="subtype") from None
    if sub not in SUBTYPES_BY_TYPE[type]:
        raise LedgerError(
            "subtype_type_mismatch", "The subtype is not valid for this type.", field="subtype"
        )
    if sub in CASH_SUBTYPES and currency is None:
        raise LedgerError(
            "currency_required", "Cash and card accounts need a currency.", field="currency"
        )
    if currency is not None and session.get(Currency, currency) is None:
        raise LedgerError("unknown_currency", "The currency is not supported.", field="currency")
    duplicate = session.scalar(
        select(Account.id).where(Account.workspace_id == workspace_id, Account.label == label)
    )
    if duplicate is not None:
        raise _label_exists()
    account = Account(
        workspace_id=workspace_id,
        label=label,
        institution_alias=institution_alias,
        type=type,
        subtype=sub,
        currency=currency,
        status=AccountStatus.ACTIVE,
    )
    try:
        with session.begin_nested():
            session.add(account)
    except IntegrityError as exc:
        if violated_constraint(exc) != "uq_account_workspace_id_label":
            raise
        raise _label_exists() from None  # a simultaneous request created it after the check
    audit(session, workspace_id, "account.created", "account", account.id, actor=actor)
    return account


def _system_account(
    session: Session,
    workspace_id: uuid.UUID,
    *,
    type: AccountType,
    subtype: AccountSubtype,
    label: str,
    currency: str | None,
) -> Account:
    """Get-or-create a workspace system account (race-safe via a savepoint)."""
    stmt = (
        select(Account)
        .where(
            Account.workspace_id == workspace_id,
            Account.type == type,
            Account.subtype == subtype,
            Account.status == AccountStatus.ACTIVE,
            Account.currency.is_(None) if currency is None else Account.currency == currency,
        )
        .order_by(Account.created_at, Account.id)
        .limit(1)
    )
    found = session.scalars(stmt).first()
    if found is not None:
        return found
    try:
        with session.begin_nested():
            account = Account(
                workspace_id=workspace_id,
                label=label,
                type=type,
                subtype=subtype,
                currency=currency,
                status=AccountStatus.ACTIVE,
            )
            session.add(account)
    except IntegrityError:
        found = session.scalars(stmt).first()
        if found is None:
            raise _conflict(
                "system_account_label_taken", "A system account label is used by another account."
            ) from None
        return found
    audit(session, workspace_id, "account.created", "account", account.id, actor="system")
    return account


#: Public get-or-create for workspace system accounts (used by categorization, WI-09).
system_account = _system_account


def opening_equity_account(session: Session, workspace_id: uuid.UUID) -> Account:
    return _system_account(
        session,
        workspace_id,
        type=AccountType.EQUITY,
        subtype=AccountSubtype.OPENING_EQUITY,
        label=OPENING_EQUITY_LABEL,
        currency=None,
    )


def rounding_account(session: Session, workspace_id: uuid.UUID) -> Account:
    return _system_account(
        session,
        workspace_id,
        type=AccountType.EXPENSE,
        subtype=AccountSubtype.ROUNDING,
        label=ROUNDING_LABEL,
        currency=None,
    )


def suspense_account(session: Session, workspace_id: uuid.UUID, currency: str) -> Account:
    """Review/suspense account for unknown counterparties (one per currency).

    Postings here are unreconciled by definition and must be excluded from official
    consumption/income reports (TODO(WI-09/WI-10): reports and review queue consume this).
    """
    return _system_account(
        session,
        workspace_id,
        type=AccountType.ASSET,
        subtype=AccountSubtype.SUSPENSE,
        label=suspense_label(currency),
        currency=currency,
    )


def transfer_clearing_account(session: Session, workspace_id: uuid.UUID, currency: str) -> Account:
    """Clearing account for confirmed internal transfers (one per currency).

    Each leg of a confirmed transfer is booked against it on the leg's own date, so the two
    legs net to zero here; it is never income, consumption or a holding.
    """
    return _system_account(
        session,
        workspace_id,
        type=AccountType.ASSET,
        subtype=AccountSubtype.TRANSFER_CLEARING,
        label=transfer_clearing_label(currency),
        currency=currency,
    )
