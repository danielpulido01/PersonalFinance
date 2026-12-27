"""Gather performance inputs from the database and run :func:`compute_performance`.

* Valuations (WI-16 ``compute_valuation``, read-only) at ``start``, ``end`` and every external
  flow date strictly inside the period (at most :data:`MAX_FLOW_VALUATIONS` dates; beyond that
  exact TWR is unavailable with reason ``too_many_flow_dates`` instead of slow).
* Journal entries dated in ``(start, end]`` that touch a broker cash/security account, with all
  their postings (``posted`` and ``reversed`` entries: a reversal is itself posted, so the pair
  nets out), each leg tagged with its role for flow classification. Reversals carry the entry
  they reverse, so a correction does not inflate contributions and withdrawals.
* Broker trades (``broker_event`` kind ``buy``/``sell`` with a resolved instrument) through
  ``end``. Broker event rows are only written when an import batch is approved (WI-15), so no
  status filter is needed; this includes sales kept for review because of unknown basis -
  they are real economic events and FIFO reports them as N/A instead of dropping them. The
  trade's cash account is mapped to the broker security account of the same alias/currency
  (if several security accounts share it the mapping is ambiguous and skipped, so the trades
  stay keyed on the cash account and FIFO reports the position as a quantity mismatch).
  Same-day trades replay in import order (source event creation, then external trade id).
* Corporate actions (``broker_event`` kind ``corporate_action``) block FIFO for their
  account/instrument from their date.
* Reference FX observations for every currency involved, from 30 days before the first event.
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ingestion.models import SourceEvent
from app.ledger.enums import AccountSubtype, AccountType
from app.ledger.models import Account, JournalEntry, Posting
from app.ledger.queries import counted_postings
from app.market_data.fx_store import load_reference_fx
from app.market_data.staleness import DEFAULT_STALENESS, StalenessPolicy
from app.portfolio.analytics.fifo import Key, TradeInput
from app.portfolio.analytics.flows import EntryLeg, EntryLegs, LegRole, external_entries
from app.portfolio.analytics.performance import (
    PerformanceInputs,
    PerformanceResult,
    compute_performance,
)
from app.portfolio.models import BrokerEvent
from app.portfolio.valuation import ValuationResult
from app.portfolio.valuation_service import compute_valuation

MAX_FLOW_VALUATIONS = 120
FX_LOOKBACK_DAYS = 30
_PORTFOLIO = (AccountSubtype.BROKER_CASH, AccountSubtype.BROKER_SECURITY)


def _role(account: Account) -> LegRole:
    if account.subtype == AccountSubtype.BROKER_CASH:
        return "portfolio_cash"
    if account.subtype == AccountSubtype.BROKER_SECURITY:
        return "portfolio_security"
    if account.type in (AccountType.INCOME, AccountType.EXPENSE):
        return "income_expense"
    return "balance_sheet"


def load_entries(session: Session, ws: uuid.UUID, start: date, end: date) -> list[EntryLegs]:
    """Counted entries in ``(start, end]`` touching the portfolio, with all their legs.

    The entry ids come from a ``MATERIALIZED`` CTE so that they are always computed once. As a
    plain subquery the planner may run them again for every entry and account: it did so until
    the first ``ANALYZE`` after an import, which took seconds with a few hundred entries.
    """
    accounts = {a.id: a for a in session.scalars(select(Account).where(Account.workspace_id == ws))}
    portfolio = [i for i, a in accounts.items() if a.subtype in _PORTFOLIO]
    touching = (
        counted_postings(ws, through=end)
        .with_only_columns(Posting.entry_id)
        .where(JournalEntry.effective_date > start, Posting.account_id.in_(portfolio))
        .distinct()
        .cte("portfolio_entry")
        .prefix_with("MATERIALIZED")
    )
    rows = session.execute(
        select(
            JournalEntry.id,
            JournalEntry.effective_date,
            JournalEntry.reversal_of,
            Posting.account_id,
            Posting.currency,
            Posting.signed_amount_native,
        )
        .join(
            Posting,
            (Posting.workspace_id == JournalEntry.workspace_id)
            & (Posting.entry_id == JournalEntry.id),
        )
        .where(JournalEntry.workspace_id == ws, JournalEntry.id.in_(select(touching.c.entry_id)))
        .order_by(JournalEntry.effective_date, JournalEntry.id, Posting.id)
    ).all()
    legs: dict[uuid.UUID, list[EntryLeg]] = {}
    heads: dict[uuid.UUID, tuple[date, uuid.UUID | None]] = {}
    for entry_id, day, reversal_of, account_id, currency, amount in rows:
        heads[entry_id] = (day, reversal_of)
        legs.setdefault(entry_id, []).append(
            EntryLeg(
                account_id=account_id,
                role=_role(accounts[account_id]),
                currency=currency,
                amount=Decimal(amount),
            )
        )
    return [
        EntryLegs(i, day, tuple(legs[i]), reversal_of) for i, (day, reversal_of) in heads.items()
    ]


def _security_accounts(session: Session, ws: uuid.UUID) -> dict[uuid.UUID, uuid.UUID]:
    """Broker cash account id -> broker security account id (same alias and currency)."""
    accounts = session.scalars(
        select(Account).where(Account.workspace_id == ws, Account.subtype.in_(_PORTFOLIO))
    ).all()
    candidates: dict[tuple[str | None, str | None], list[uuid.UUID]] = {}
    for a in accounts:
        if a.subtype == AccountSubtype.BROKER_SECURITY:
            candidates.setdefault((a.institution_alias, a.currency), []).append(a.id)
    # Ambiguous alias/currency (several security accounts): do not guess one.
    security = {k: ids[0] for k, ids in candidates.items() if len(ids) == 1}
    return {
        a.id: security[(a.institution_alias, a.currency)]
        for a in accounts
        if a.subtype == AccountSubtype.BROKER_CASH and (a.institution_alias, a.currency) in security
    }


def load_trades(
    session: Session, ws: uuid.UUID, end: date
) -> tuple[list[TradeInput], dict[Key, date]]:
    mapping = _security_accounts(session, ws)
    rows = session.scalars(
        select(BrokerEvent)
        .join(
            SourceEvent,
            (SourceEvent.workspace_id == BrokerEvent.workspace_id)
            & (SourceEvent.id == BrokerEvent.source_event_id),
        )
        .where(
            BrokerEvent.workspace_id == ws,
            BrokerEvent.trade_date <= end,
            BrokerEvent.instrument_id.is_not(None),
            BrokerEvent.kind.in_(("buy", "sell", "corporate_action")),
        )
        .order_by(
            BrokerEvent.trade_date,
            SourceEvent.created_at,
            BrokerEvent.external_trade_id,
            BrokerEvent.id,
        )
    ).all()
    trades: list[TradeInput] = []
    blocked: dict[Key, date] = {}
    for ev in rows:
        if ev.instrument_id is None:  # pragma: no cover - filtered in SQL
            continue
        account = mapping.get(ev.account_id, ev.account_id)
        key = (account, ev.instrument_id)
        if ev.kind == "corporate_action":
            blocked[key] = min(blocked.get(key, ev.trade_date), ev.trade_date)
            continue
        if ev.quantity is None or ev.proceeds is None or ev.quantity == 0:
            continue
        trades.append(
            TradeInput(
                id=ev.id,
                account_id=account,
                instrument_id=ev.instrument_id,
                trade_date=ev.trade_date,
                side="buy" if ev.kind == "buy" else "sell",
                quantity=abs(Decimal(ev.quantity)),
                gross_amount=abs(Decimal(ev.proceeds)),
                currency=ev.trade_currency,
                commission=Decimal(ev.fee) if ev.fee is not None else Decimal(0),
                commission_currency=ev.fee_currency,
            )
        )
    return trades, blocked


def gather_performance_inputs(
    session: Session,
    ws: uuid.UUID,
    start: date,
    end: date,
    reporting_currency: str,
    *,
    stale: StalenessPolicy = DEFAULT_STALENESS,
) -> PerformanceInputs:
    def valuation(day: date) -> ValuationResult:
        return compute_valuation(
            session,
            ws,
            day,
            reporting_currency,
            stale=stale,
        )

    entries = load_entries(session, ws, start, end)
    flow_dates = sorted({e.effective_date for e in external_entries(entries)} - {end})
    flow_valuations = (
        {d: valuation(d) for d in flow_dates} if len(flow_dates) <= MAX_FLOW_VALUATIONS else {}
    )
    trades, blocked = load_trades(session, ws, end)
    currencies = {leg.currency for e in entries for leg in e.legs}
    currencies |= {t.currency for t in trades}
    currencies |= {t.commission_currency for t in trades if t.commission_currency}
    first = min([start, *(t.trade_date for t in trades)])
    return PerformanceInputs(
        start=start,
        end=end,
        reporting_currency=reporting_currency,
        start_valuation=valuation(start),
        end_valuation=valuation(end),
        flow_valuations=flow_valuations,
        entries=entries,
        trades=trades,
        fx=load_reference_fx(
            session,
            currencies,
            reporting_currency,
            end,
            window=first - timedelta(days=FX_LOOKBACK_DAYS),
        ),
        blocked_from=blocked,
        stale=stale,
        flow_dates_over_limit=len(flow_dates) > MAX_FLOW_VALUATIONS,
    )


def compute_portfolio_performance(
    session: Session,
    ws: uuid.UUID,
    start: date,
    end: date,
    reporting_currency: str,
    *,
    stale: StalenessPolicy = DEFAULT_STALENESS,
) -> PerformanceResult:
    """Read-only performance over ``(start, end]`` (nothing persisted)."""
    return compute_performance(
        gather_performance_inputs(
            session,
            ws,
            start,
            end,
            reporting_currency,
            stale=stale,
        )
    )
