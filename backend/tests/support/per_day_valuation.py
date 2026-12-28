"""Valuation inputs gathered for one day at a time: the reference for tests of the real reader.

This is how ``app.portfolio.valuation_service`` read them until issue #107, with one set of
queries per day. The real reader loads several days at once and has to return the same inputs.
It is deliberately a copy: do not share code with the reader or optimize it.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import ColumnElement, and_, func, or_, select, tuple_
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.orm import Session

from app.core.models import Instrument
from app.ingestion.models import SourceFile
from app.ledger import queries
from app.ledger.enums import AccountSubtype
from app.ledger.models import Account, BalanceSnapshot, Posting
from app.ledger.queries import counted_postings
from app.market_data.fx import CurrencyPair, FxObservation, RateBasis, kinds_for
from app.market_data.fx_store import AS_OF_WINDOW_DAYS, to_observation
from app.market_data.models import FxRate, PriceKind, SecurityPrice
from app.market_data.price_store import PRICE_LOOKBACK_DAYS, to_price_observation
from app.market_data.prices import PriceObservation
from app.market_data.staleness import DEFAULT_STALENESS, StalenessPolicy
from app.portfolio.models import PositionSnapshot
from app.portfolio.valuation import (
    CashInput,
    CashSnapshotRef,
    PositionInput,
    SnapshotRef,
    ValuationInputs,
)


def quantities(
    session: Session,
    workspace_id: uuid.UUID,
    account_ids: Iterable[uuid.UUID],
    *,
    through: date | None = None,
) -> dict[tuple[uuid.UUID, uuid.UUID], Decimal]:
    """Signed quantity per (account, instrument) with counted instrument postings."""
    ids = list(account_ids)
    if not ids:
        return {}
    rows = session.execute(
        counted_postings(workspace_id, through=through)
        .with_only_columns(
            Posting.account_id, Posting.instrument_id, func.sum(Posting.signed_quantity)
        )
        .where(Posting.account_id.in_(ids), Posting.instrument_id.is_not(None))
        .group_by(Posting.account_id, Posting.instrument_id)
    )
    return {(a, i): Decimal(q) for a, i, q in rows if i is not None and q is not None}


def load_price_candidates(
    session: Session, instrument_ids: Iterable[uuid.UUID], as_of: date
) -> list[PriceObservation]:
    """Observations an as-of price lookup needs for each instrument.

    Per instrument: every revision on its latest date ``<= as_of`` (within
    :data:`PRICE_LOOKBACK_DAYS`); when nothing is dated on or before ``as_of`` the earliest
    future date is included so the lookup can say ``only_future_observations``.
    """
    ids = list(set(instrument_ids))
    if not ids:
        return []
    floor = as_of - timedelta(days=PRICE_LOOKBACK_DAYS)
    past = (
        select(SecurityPrice.instrument_id, func.max(SecurityPrice.price_date).label("day"))
        .where(
            SecurityPrice.instrument_id.in_(ids),
            SecurityPrice.price_date.between(floor, as_of),
        )
        .group_by(SecurityPrice.instrument_id)
    )
    future = (
        select(SecurityPrice.instrument_id, func.min(SecurityPrice.price_date).label("day"))
        .where(SecurityPrice.instrument_id.in_(ids), SecurityPrice.price_date > as_of)
        .group_by(SecurityPrice.instrument_id)
    )
    wanted = {(r.instrument_id, r.day) for r in session.execute(past)}
    with_past = {i for i, _ in wanted}
    wanted |= {
        (r.instrument_id, r.day)
        for r in session.execute(future)
        if r.instrument_id not in with_past
    }
    if not wanted:
        return []
    rows = session.scalars(
        select(SecurityPrice).where(
            tuple_(SecurityPrice.instrument_id, SecurityPrice.price_date).in_(list(wanted))
        )
    ).all()
    return [to_price_observation(r) for r in rows]


def _pair_filter(pair: CurrencyPair) -> ColumnElement[bool]:
    direct = and_(FxRate.base_currency == pair.base, FxRate.quote_currency == pair.quote)
    inverse = and_(FxRate.base_currency == pair.quote, FxRate.quote_currency == pair.base)
    return or_(direct, inverse)


def load_as_of_candidates(
    session: Session,
    pair: CurrencyPair,
    as_of: date,
    kinds: Iterable[PriceKind],
) -> list[FxObservation]:
    """Observations an as-of lookup on ``as_of`` needs (latest date <= as_of, plus a window).

    When nothing is dated on or before ``as_of``, the earliest future date is returned so the
    pure lookup can report ``only_future_observations`` instead of ``no_observation``.
    """
    scope = (_pair_filter(pair), FxRate.price_kind.in_(list(kinds)))
    base = select(FxRate).where(*scope)
    latest_day = session.scalar(
        select(func.max(FxRate.rate_date)).where(*scope, FxRate.rate_date <= as_of)
    )
    if latest_day is not None:
        query = base.where(
            FxRate.rate_date.between(latest_day - timedelta(days=AS_OF_WINDOW_DAYS), as_of)
        )
    else:
        first_future = session.scalar(
            select(func.min(FxRate.rate_date)).where(*scope, FxRate.rate_date > as_of)
        )
        if first_future is None:
            return []
        query = base.where(FxRate.rate_date == first_future)
    return [to_observation(r) for r in session.scalars(query).all()]


def _accounts(session: Session, ws: uuid.UUID, subtype: AccountSubtype) -> dict[uuid.UUID, Account]:
    rows = session.scalars(
        select(Account).where(Account.workspace_id == ws, Account.subtype == subtype)
    ).all()
    return {a.id: a for a in rows}


def _latest_snapshots(
    session: Session, ws: uuid.UUID, account_ids: list[uuid.UUID], as_of: date
) -> dict[tuple[uuid.UUID, uuid.UUID], PositionSnapshot]:
    if not account_ids:
        return {}
    rows = session.scalars(
        select(PositionSnapshot)
        .join(
            SourceFile,
            (SourceFile.workspace_id == PositionSnapshot.workspace_id)
            & (SourceFile.id == PositionSnapshot.source_file_id),
        )
        .where(
            PositionSnapshot.workspace_id == ws,
            PositionSnapshot.account_id.in_(account_ids),
            PositionSnapshot.as_of_date <= as_of,
        )
        .ext(distinct_on(PositionSnapshot.account_id, PositionSnapshot.instrument_id))
        .order_by(
            PositionSnapshot.account_id,
            PositionSnapshot.instrument_id,
            PositionSnapshot.as_of_date.desc(),
            SourceFile.imported_at.desc(),
            PositionSnapshot.id.desc(),
        )
    ).all()
    return {(s.account_id, s.instrument_id): s for s in rows}


def _latest_cash_snapshots(
    session: Session, ws: uuid.UUID, accounts: dict[uuid.UUID, Account], as_of: date
) -> dict[uuid.UUID, BalanceSnapshot]:
    if not accounts:
        return {}
    rows = session.scalars(
        select(BalanceSnapshot)
        .where(
            BalanceSnapshot.workspace_id == ws,
            BalanceSnapshot.account_id.in_(list(accounts)),
            BalanceSnapshot.as_of_date <= as_of,
            BalanceSnapshot.kind == "closing",
        )
        .ext(distinct_on(BalanceSnapshot.account_id))
        .order_by(
            BalanceSnapshot.account_id,
            BalanceSnapshot.as_of_date.desc(),
            BalanceSnapshot.imported_at.desc(),
            BalanceSnapshot.id.desc(),
        )
    ).all()
    return {s.account_id: s for s in rows if s.currency == accounts[s.account_id].currency}


def _prices_on(session: Session, pairs: set[tuple[uuid.UUID, date]]) -> list[PriceObservation]:
    if not pairs:
        return []
    rows = session.scalars(
        select(SecurityPrice).where(
            tuple_(SecurityPrice.instrument_id, SecurityPrice.price_date).in_(list(pairs))
        )
    ).all()
    return [to_price_observation(r) for r in rows]


def gather_inputs(
    session: Session,
    ws: uuid.UUID,
    as_of: date,
    reporting_currency: str,
    *,
    stale: StalenessPolicy = DEFAULT_STALENESS,
) -> ValuationInputs:
    security = _accounts(session, ws, AccountSubtype.BROKER_SECURITY)
    cash_accounts = _accounts(session, ws, AccountSubtype.BROKER_CASH)
    held = quantities(session, ws, security, through=as_of)
    snapshots = _latest_snapshots(session, ws, list(security), as_of)
    keys = set(held) | set(snapshots)
    instruments = {
        i.id: i
        for i in session.scalars(
            select(Instrument).where(Instrument.id.in_(list({i for _, i in keys})))
        ).all()
    }
    at_snapshot: dict[date, dict[tuple[uuid.UUID, uuid.UUID], Decimal]] = {}
    for day in {s.as_of_date for s in snapshots.values()}:
        at_snapshot[day] = quantities(session, ws, security, through=day)
    positions = []
    for key in sorted(keys, key=lambda k: (str(k[0]), str(k[1]))):
        account_id, instrument_id = key
        snap = snapshots.get(key)
        instrument = instruments[instrument_id]
        positions.append(
            PositionInput(
                account_id=account_id,
                instrument_id=instrument_id,
                ledger_quantity=held.get(key, Decimal(0)),
                snapshot=SnapshotRef(
                    id=snap.id,
                    as_of_date=snap.as_of_date,
                    quantity=snap.quantity,
                    currency=snap.currency,
                    reported_price=snap.reported_price,
                    reported_market_value=snap.reported_market_value,
                )
                if snap
                else None,
                ledger_quantity_at_snapshot=at_snapshot[snap.as_of_date].get(key, Decimal(0))
                if snap
                else None,
                symbol=instrument.symbol,
                account_label=security[account_id].label,
                quote_currency=instrument.quote_currency,
            )
        )

    balances = queries.balances(session, ws, cash_accounts, through=as_of)
    cash_snaps = _latest_cash_snapshots(session, ws, cash_accounts, as_of)
    cash = []
    for account_id in sorted(set(balances) | set(cash_snaps), key=str):
        account = cash_accounts[account_id]
        if account.currency is None:  # pragma: no cover - broker cash accounts have a currency
            continue
        snap_row = cash_snaps.get(account_id)
        cash_snapshot = None
        if snap_row is not None:
            at = queries.balances(session, ws, [account_id], through=snap_row.as_of_date)
            cash_snapshot = CashSnapshotRef(
                id=snap_row.id,
                as_of_date=snap_row.as_of_date,
                amount=snap_row.signed_amount_native,
                ledger_at_snapshot=at.get(account_id, Decimal(0)),
            )
        cash.append(
            CashInput(
                account_id=account_id,
                currency=account.currency,
                balance=balances.get(account_id, Decimal(0)),
                snapshot=cash_snapshot,
                account_label=account.label,
            )
        )

    instrument_ids = {p.instrument_id for p in positions}
    prices = load_price_candidates(session, instrument_ids, as_of)
    prices += _prices_on(
        session, {(p.instrument_id, p.snapshot.as_of_date) for p in positions if p.snapshot}
    )
    unique_prices = list({(o.id or uuid.uuid4()): o for o in prices}.values())
    currencies = {o.currency for o in unique_prices}
    currencies |= {p.snapshot.currency for p in positions if p.snapshot}
    currencies |= {c.currency for c in cash}
    fx = []
    for currency in sorted(currencies - {reporting_currency}):
        pair = CurrencyPair(currency, reporting_currency)
        fx += load_as_of_candidates(session, pair, as_of, kinds_for(RateBasis.REFERENCE))
    return ValuationInputs(
        as_of=as_of,
        reporting_currency=reporting_currency,
        positions=positions,
        cash=cash,
        prices=unique_prices,
        fx=fx,
        stale=stale,
    )
