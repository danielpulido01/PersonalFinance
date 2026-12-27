"""Journal patterns for broker activity (pure; blueprint section 3 example journal patterns).

Amounts are native, debit-positive / credit-negative. Every function returns the postings of
one balanced entry; :mod:`app.portfolio.broker_posting` wraps them in a ``DraftEntry`` and posts
them through the WI-07 posting service.

=================  ===========================================  ==============================
Event              Debit                                        Credit
=================  ===========================================  ==============================
Deposit            Broker cash                                  Suspense (1)
Withdrawal         Suspense (1)                                 Broker cash
Buy                Broker security (cost = -proceeds, + qty)    Broker cash
Sell (known basis) Broker cash (net proceeds)                   Broker security (carrying
                                                                value of disposed lots, - qty);
                                                                realized gain/loss balances
Commission         Brokerage fees (expense; MVP policy)         Broker cash
Dividend / PIL     Broker cash                                  Investment income
Withholding tax    Withholding tax (expense, not consumption)   Broker cash
Fee                Brokerage fees (expense, not consumption)    Broker cash
Interest received  Broker cash                                  Interest income
Interest paid      Brokerage fees (expense; MVP policy)         Broker cash
=================  ===========================================  ==============================

(1) Until the owner confirms the transfer matched with the bank side: both suspense legs are then
re-pointed to transfer clearing (:mod:`app.ledger.transfers`).

A sale whose basis is incomplete is never turned into postings here: the caller keeps it for
review instead of fabricating a gain.

Commission legs are in the commission currency, which may differ from the trade currency:
they carry ``commission_fx_rate_id`` (``None`` when the commission is in the book currency),
never the trade's rate.

Known limitation: the ledger rejects zero-amount postings, so a sale of lots whose known
carrying value is exactly zero (e.g. free shares) emits no security line and the ledger
instrument quantity is not reduced; lots/disposals and position snapshots stay authoritative.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from decimal import Decimal

from app.ledger.domain import DraftPosting


@dataclass(frozen=True)
class TradeAccounts:
    cash: uuid.UUID
    security: uuid.UUID
    fees: uuid.UUID
    realized: uuid.UUID
    #: Broker cash account of the commission currency (when it differs from the trade's).
    commission_cash: uuid.UUID | None = None


def cash_event_postings(
    *,
    cash_account: uuid.UUID,
    counter_account: uuid.UUID,
    amount: Decimal,
    currency: str,
    fx_rate_id: uuid.UUID | None = None,
) -> tuple[DraftPosting, ...]:
    """Money into broker cash (``amount`` > 0) is a debit there; the counter leg balances it."""
    if amount == 0:
        raise ValueError("cash event amount must be nonzero")
    return (
        DraftPosting(cash_account, amount, currency, fx_rate_id=fx_rate_id),
        DraftPosting(counter_account, -amount, currency, fx_rate_id=fx_rate_id),
    )


def _commission(
    accounts: TradeAccounts,
    commission: Decimal | None,
    currency: str,
    fx_rate_id: uuid.UUID | None,
) -> tuple[DraftPosting, ...]:
    """``currency``/``fx_rate_id`` are the commission's own currency and rate."""
    if commission is None or commission == 0:
        return ()
    cash = accounts.commission_cash or accounts.cash
    # IBKR reports commission as a negative cash amount: expense it (MVP policy).
    return (
        DraftPosting(accounts.fees, -commission, currency, fx_rate_id=fx_rate_id),
        DraftPosting(cash, commission, currency, fx_rate_id=fx_rate_id),
    )


def _commission_terms(
    currency: str,
    commission_currency: str | None,
    fx_rate_id: uuid.UUID | None,
    commission_fx_rate_id: uuid.UUID | None,
) -> tuple[str, uuid.UUID | None]:
    """Currency and FX rate of the commission legs.

    Same currency as the trade: the trade's rate. Different currency: its own rate
    (``commission_fx_rate_id``, ``None`` for a book-currency commission).
    """
    if commission_currency is None or commission_currency == currency:
        return currency, fx_rate_id
    return commission_currency, commission_fx_rate_id


def buy_postings(
    *,
    accounts: TradeAccounts,
    instrument_id: uuid.UUID,
    quantity: Decimal,
    proceeds: Decimal,
    currency: str,
    commission: Decimal | None = None,
    commission_currency: str | None = None,
    fx_rate_id: uuid.UUID | None = None,
    commission_fx_rate_id: uuid.UUID | None = None,
) -> tuple[DraftPosting, ...]:
    """Asset exchange: security at cost (``-proceeds``) against broker cash."""
    if quantity <= 0 or proceeds >= 0:
        raise ValueError("a buy has positive quantity and negative proceeds")
    cost = -proceeds
    return (
        DraftPosting(
            accounts.security,
            cost,
            currency,
            fx_rate_id=fx_rate_id,
            instrument_id=instrument_id,
            quantity=quantity,
        ),
        DraftPosting(accounts.cash, proceeds, currency, fx_rate_id=fx_rate_id),
        *_commission(
            accounts,
            commission,
            *_commission_terms(currency, commission_currency, fx_rate_id, commission_fx_rate_id),
        ),
    )


def sell_postings(
    *,
    accounts: TradeAccounts,
    instrument_id: uuid.UUID,
    quantity: Decimal,
    proceeds: Decimal,
    carrying_value: Decimal,
    currency: str,
    commission: Decimal | None = None,
    commission_currency: str | None = None,
    fx_rate_id: uuid.UUID | None = None,
    commission_fx_rate_id: uuid.UUID | None = None,
) -> tuple[DraftPosting, ...]:
    """Debit cash, credit the disposed lots' carrying value, balance with realized gain/loss.

    ``quantity`` is the signed (negative) executed quantity; ``carrying_value`` the known
    allocated cost of the disposed lots (>= 0). A gain is a credit on the realized account.
    """
    if quantity >= 0:
        raise ValueError("a sell has negative quantity")
    if carrying_value < 0:
        raise ValueError("carrying value must not be negative")
    lines: list[DraftPosting] = []
    if proceeds != 0:
        lines.append(DraftPosting(accounts.cash, proceeds, currency, fx_rate_id=fx_rate_id))
    if carrying_value != 0:
        lines.append(
            DraftPosting(
                accounts.security,
                -carrying_value,
                currency,
                fx_rate_id=fx_rate_id,
                instrument_id=instrument_id,
                quantity=quantity,
            )
        )
    gain = proceeds - carrying_value
    if gain != 0:
        lines.append(DraftPosting(accounts.realized, -gain, currency, fx_rate_id=fx_rate_id))
    lines.extend(
        _commission(
            accounts,
            commission,
            *_commission_terms(currency, commission_currency, fx_rate_id, commission_fx_rate_id),
        )
    )
    return tuple(lines)
