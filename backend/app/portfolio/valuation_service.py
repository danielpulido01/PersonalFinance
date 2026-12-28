"""Gather valuation inputs from the database, run :func:`value_portfolio`, persist runs.

* :func:`gather_inputs` - positions (broker security accounts: posted ledger quantities plus the
  latest position snapshot ``<= as_of``), broker cash balances (posted ledger) with their latest
  closing balance snapshot, price and FX observations needed on ``as_of``.
* :func:`compute_valuation` - pure valuation of those inputs (no writes).
* :func:`gather_inputs_by_day`, :func:`compute_valuations` - the same for several days, reading
  the database once.
* :func:`persist_valuation` - persist ``valuation_run`` + ``valuation_item`` rows.

Only *posted* ledger history counts (``posted`` and ``reversed`` entries; a reversal is itself a
posted entry, so the pair nets out). Broker events kept for review (not posted) are not in the
ledger quantity; the snapshot anchor covers them once the broker reports the position.
Allocation, gain, returns and FIFO P&L (WI-17) build on these valuations in
:mod:`app.portfolio.analytics`.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.orm import Session

from app.core.days import as_of_each_day, day_index
from app.core.models import Instrument
from app.ledger import queries
from app.ledger.enums import AccountSubtype
from app.ledger.models import Account, BalanceSnapshot
from app.market_data.fx_store import load_reference_fx_by_day
from app.market_data.price_store import candidate_price_dates, load_prices_on
from app.market_data.prices import PriceObservation
from app.market_data.staleness import DEFAULT_STALENESS, StalenessPolicy
from app.portfolio.models import PositionSnapshot, ValuationItem, ValuationRun
from app.portfolio.valuation import (
    CashInput,
    CashSnapshotRef,
    PositionInput,
    SnapshotRef,
    ValuationInputs,
    ValuationResult,
    value_portfolio,
)
from app.sources.models import SourceFile


def _accounts(session: Session, ws: uuid.UUID, subtype: AccountSubtype) -> dict[uuid.UUID, Account]:
    rows = session.scalars(
        select(Account).where(Account.workspace_id == ws, Account.subtype == subtype)
    ).all()
    return {a.id: a for a in rows}


def _later[V](_earlier: V, later: V) -> V:
    return later


def _latest_snapshots(
    session: Session, ws: uuid.UUID, account_ids: list[uuid.UUID], days: Sequence[date]
) -> dict[date, dict[tuple[uuid.UUID, uuid.UUID], PositionSnapshot]]:
    """The latest position snapshot per account and instrument, for each day."""
    if not account_ids:
        return {day: {} for day in days}
    index = day_index(PositionSnapshot.as_of_date, days).label("day_index")
    rows = session.execute(
        select(index, PositionSnapshot)
        .join(
            SourceFile,
            (SourceFile.workspace_id == PositionSnapshot.workspace_id)
            & (SourceFile.id == PositionSnapshot.source_file_id),
        )
        .where(
            PositionSnapshot.workspace_id == ws,
            PositionSnapshot.account_id.in_(account_ids),
            PositionSnapshot.as_of_date <= days[-1],
        )
        .ext(distinct_on(index, PositionSnapshot.account_id, PositionSnapshot.instrument_id))
        .order_by(
            index,
            PositionSnapshot.account_id,
            PositionSnapshot.instrument_id,
            PositionSnapshot.as_of_date.desc(),
            SourceFile.imported_at.desc(),
            PositionSnapshot.id.desc(),
        )
    )
    found = ((n, (s.account_id, s.instrument_id), s) for n, s in rows)
    return as_of_each_day(days, found, _later)


def _latest_cash_snapshots(
    session: Session, ws: uuid.UUID, accounts: dict[uuid.UUID, Account], days: Sequence[date]
) -> dict[date, dict[uuid.UUID, BalanceSnapshot]]:
    """The latest closing balance per account, for each day. It is not used (and no older one
    either) when its currency is not the account's."""
    if not accounts:
        return {day: {} for day in days}
    index = day_index(BalanceSnapshot.as_of_date, days).label("day_index")
    rows = session.execute(
        select(index, BalanceSnapshot)
        .where(
            BalanceSnapshot.workspace_id == ws,
            BalanceSnapshot.account_id.in_(list(accounts)),
            BalanceSnapshot.as_of_date <= days[-1],
            BalanceSnapshot.kind == "closing",
        )
        .ext(distinct_on(index, BalanceSnapshot.account_id))
        .order_by(
            index,
            BalanceSnapshot.account_id,
            BalanceSnapshot.as_of_date.desc(),
            BalanceSnapshot.imported_at.desc(),
            BalanceSnapshot.id.desc(),
        )
    )
    latest = as_of_each_day(days, ((n, s.account_id, s) for n, s in rows), _later)
    return {
        day: {a: s for a, s in found.items() if s.currency == accounts[a].currency}
        for day, found in latest.items()
    }


def _positions_by_day(
    session: Session, ws: uuid.UUID, days: Sequence[date]
) -> dict[date, list[PositionInput]]:
    accounts = _accounts(session, ws, AccountSubtype.BROKER_SECURITY)
    snapshots = _latest_snapshots(session, ws, list(accounts), days)
    snapshot_days = {s.as_of_date for found in snapshots.values() for s in found.values()}
    quantities = queries.quantities_by_day(session, ws, accounts, {*days, *snapshot_days})
    keys = {day: set(quantities[day]) | set(snapshots[day]) for day in days}
    instruments = {
        i.id: i
        for i in session.scalars(
            select(Instrument).where(
                Instrument.id.in_(list({i for found in keys.values() for _, i in found}))
            )
        )
    }

    def position(day: date, key: tuple[uuid.UUID, uuid.UUID]) -> PositionInput:
        account_id, instrument_id = key
        snap = snapshots[day].get(key)
        instrument = instruments[instrument_id]
        return PositionInput(
            account_id=account_id,
            instrument_id=instrument_id,
            ledger_quantity=quantities[day].get(key, Decimal(0)),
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
            ledger_quantity_at_snapshot=quantities[snap.as_of_date].get(key, Decimal(0))
            if snap
            else None,
            symbol=instrument.symbol,
            account_label=accounts[account_id].label,
            quote_currency=instrument.quote_currency,
        )

    return {
        day: [position(day, k) for k in sorted(keys[day], key=lambda k: (str(k[0]), str(k[1])))]
        for day in days
    }


def _cash_by_day(
    session: Session, ws: uuid.UUID, days: Sequence[date]
) -> dict[date, list[CashInput]]:
    accounts = _accounts(session, ws, AccountSubtype.BROKER_CASH)
    snapshots = _latest_cash_snapshots(session, ws, accounts, days)
    snapshot_days = {s.as_of_date for found in snapshots.values() for s in found.values()}
    balances = queries.balances_by_day(session, ws, accounts, {*days, *snapshot_days})
    out: dict[date, list[CashInput]] = {}
    for day in days:
        out[day] = []
        for account_id in sorted(set(balances[day]) | set(snapshots[day]), key=str):
            account = accounts[account_id]
            if account.currency is None:  # pragma: no cover - broker cash has a currency
                continue
            snap = snapshots[day].get(account_id)
            out[day].append(
                CashInput(
                    account_id=account_id,
                    currency=account.currency,
                    balance=balances[day].get(account_id, Decimal(0)),
                    snapshot=CashSnapshotRef(
                        id=snap.id,
                        as_of_date=snap.as_of_date,
                        amount=snap.signed_amount_native,
                        ledger_at_snapshot=balances[snap.as_of_date].get(account_id, Decimal(0)),
                    )
                    if snap
                    else None,
                    account_label=account.label,
                )
            )
    return out


def _prices_by_day(
    session: Session, positions: dict[date, list[PositionInput]]
) -> dict[date, list[PriceObservation]]:
    """Per day, the prices its as-of lookups need and those of its snapshot dates, no others: a
    price that only another day needs could change a missing price into a stale one."""
    instruments = {p.instrument_id for found in positions.values() for p in found}
    candidates = candidate_price_dates(session, instruments, positions)
    needed: dict[date, set[tuple[uuid.UUID, date]]] = {}
    for day, found in positions.items():
        needed[day] = {(p.instrument_id, p.snapshot.as_of_date) for p in found if p.snapshot}
        for p in found:
            price_date = candidates.get((day, p.instrument_id))
            if price_date is not None:
                needed[day].add((p.instrument_id, price_date))
    prices = load_prices_on(session, {pair for pairs in needed.values() for pair in pairs})
    return {
        day: [price for pair in pairs for price in prices.get(pair, ())]
        for day, pairs in needed.items()
    }


def gather_inputs_by_day(
    session: Session,
    ws: uuid.UUID,
    days: Iterable[date],
    reporting_currency: str,
    *,
    stale: StalenessPolicy = DEFAULT_STALENESS,
) -> dict[date, ValuationInputs]:
    """The inputs of a valuation on each of ``days``.

    The number of queries does not depend on the number of days, and every day gets exactly the
    inputs it would get if it were read alone.
    """
    ordered = sorted(set(days))
    if not ordered:
        return {}
    positions = _positions_by_day(session, ws, ordered)
    cash = _cash_by_day(session, ws, ordered)
    prices = _prices_by_day(session, positions)
    currencies = {
        day: {o.currency for o in prices[day]}
        | {p.snapshot.currency for p in positions[day] if p.snapshot}
        | {c.currency for c in cash[day]}
        for day in ordered
    }
    fx = load_reference_fx_by_day(
        session, {c for found in currencies.values() for c in found}, reporting_currency, ordered
    )
    return {
        day: ValuationInputs(
            as_of=day,
            reporting_currency=reporting_currency,
            positions=positions[day],
            cash=cash[day],
            prices=prices[day],
            fx=[o for c in sorted(currencies[day] & set(fx)) for o in fx[c][day]],
            stale=stale,
        )
        for day in ordered
    }


def gather_inputs(
    session: Session,
    ws: uuid.UUID,
    as_of: date,
    reporting_currency: str,
    *,
    stale: StalenessPolicy = DEFAULT_STALENESS,
) -> ValuationInputs:
    return gather_inputs_by_day(session, ws, [as_of], reporting_currency, stale=stale)[as_of]


def compute_valuations(
    session: Session,
    ws: uuid.UUID,
    days: Iterable[date],
    reporting_currency: str,
    *,
    stale: StalenessPolicy = DEFAULT_STALENESS,
) -> dict[date, ValuationResult]:
    """Read-only valuations on several days (nothing persisted)."""
    inputs = gather_inputs_by_day(session, ws, days, reporting_currency, stale=stale)
    return {day: value_portfolio(found) for day, found in inputs.items()}


def compute_valuation(
    session: Session,
    ws: uuid.UUID,
    as_of: date,
    reporting_currency: str,
    *,
    stale: StalenessPolicy = DEFAULT_STALENESS,
) -> ValuationResult:
    """Read-only valuation (nothing persisted)."""
    return compute_valuations(session, ws, [as_of], reporting_currency, stale=stale)[as_of]


@dataclass(frozen=True)
class PersistedRun:
    run: ValuationRun
    items: list[ValuationItem]
    result: ValuationResult


def persist_valuation(session: Session, ws: uuid.UUID, result: ValuationResult) -> PersistedRun:
    """Insert the run and its items (caller owns the transaction)."""
    run = ValuationRun(
        workspace_id=ws,
        as_of_date=result.as_of,
        reporting_currency=result.reporting_currency,
        policy_version=result.policy_version,
        input_manifest_hash=result.input_manifest_hash,
        status=result.status,
        computed_at=datetime.now(UTC),
        coverage=result.stored_coverage(),
    )
    session.add(run)
    session.flush()
    items = []
    for line in result.lines:
        item = ValuationItem(
            workspace_id=ws,
            run_id=run.id,
            account_id=line.account_id,
            instrument_id=line.instrument_id,
            native_value=line.native_value,
            native_currency=line.native_currency,
            rate_id=line.fx.rate_id if line.fx else None,
            price_id=line.price.price_id if line.price else None,
            reporting_value=line.reporting_value,
            quality_reason=line.quality_reason,
        )
        session.add(item)
        items.append(item)
    session.flush()
    return PersistedRun(run, items, result)


def valuation_items(session: Session, run: ValuationRun) -> Sequence[ValuationItem]:
    """The lines of a persisted valuation."""
    return session.scalars(
        select(ValuationItem)
        .where(ValuationItem.workspace_id == run.workspace_id, ValuationItem.run_id == run.id)
        .order_by(ValuationItem.id)
    ).all()
