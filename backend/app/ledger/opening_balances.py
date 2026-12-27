"""Opening balances, booked against Opening balance equity (never income).

Every function runs inside the caller's transaction and never commits.
"""

from __future__ import annotations

import uuid
from datetime import date

from sqlalchemy.orm import Session

from app.core.money import MoneyError, to_storage_money
from app.ledger.accounts import opening_equity_account
from app.ledger.domain import DraftEntry, DraftPosting, LedgerError
from app.ledger.enums import AccountSubtype, AccountType, EntryType
from app.ledger.models import Account, JournalEntry
from app.ledger.service import post_entry


def post_opening_balance(
    session: Session,
    workspace_id: uuid.UUID,
    account: Account,
    *,
    balance: object,
    effective_date: date,
    fx_rate_id: uuid.UUID | None = None,
    actor: str = "owner",
    idempotency_key: str | None = None,
) -> JournalEntry:
    """Book an opening balance against Opening equity (never income).

    ``balance`` uses the account's natural sign: positive = money held (asset) or owed
    (liability). Idempotent per account (default key ``opening:<account_id>``).
    """
    draft = opening_balance_draft(
        session,
        workspace_id,
        account,
        balance=balance,
        effective_date=effective_date,
        fx_rate_id=fx_rate_id,
        idempotency_key=idempotency_key or f"opening:{account.id}",
    )
    return post_entry(session, workspace_id, draft, actor=actor).entry


def opening_balance_draft(
    session: Session,
    workspace_id: uuid.UUID,
    account: Account,
    *,
    balance: object,
    effective_date: date,
    fx_rate_id: uuid.UUID | None = None,
    idempotency_key: str | None = None,
) -> DraftEntry:
    """Validated (unposted) opening balance entry; see :func:`post_opening_balance`."""
    if account.type not in (AccountType.ASSET, AccountType.LIABILITY):
        raise LedgerError(
            "opening_balance_not_allowed",
            "Opening balances apply to asset and liability accounts.",
            field="opening_balance",
        )
    if account.currency is None or account.subtype == AccountSubtype.BROKER_SECURITY:
        raise LedgerError(
            "opening_balance_not_allowed",
            "Opening balances need a single-currency cash-like account.",
            field="opening_balance",
        )
    try:
        amount = to_storage_money(balance)
    except MoneyError:
        raise LedgerError(
            "invalid_amount", "Opening balance is not a valid decimal.", field="opening_balance"
        ) from None
    if amount == 0:
        raise LedgerError(
            "zero_posting", "Opening balance must be nonzero.", field="opening_balance"
        )
    signed = amount if account.type == AccountType.ASSET else -amount
    equity = opening_equity_account(session, workspace_id)
    draft = DraftEntry(
        effective_date=effective_date,
        type=EntryType.OPENING_BALANCE,
        description="Opening balance",
        idempotency_key=idempotency_key,
        postings=(
            DraftPosting(account.id, signed, account.currency, fx_rate_id=fx_rate_id),
            DraftPosting(equity.id, -signed, account.currency, fx_rate_id=fx_rate_id),
        ),
    )
    return draft
