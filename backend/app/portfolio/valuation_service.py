"""Gather valuation inputs from the database, run :func:`value_portfolio`, persist runs.

* :func:`gather_inputs` - positions (broker security accounts: posted ledger quantities plus the
  latest position snapshot ``<= as_of``), broker cash balances (posted ledger) with their latest
  closing balance snapshot, price and FX observations needed on ``as_of``.
* :func:`compute_valuation` - pure valuation of those inputs (no writes).
* :func:`create_valuation_run` - persist ``valuation_run`` + ``valuation_item`` rows.

Only *posted* ledger history counts (``posted`` and ``reversed`` entries; a reversal is itself a
posted entry, so the pair nets out). Broker events kept for review (not posted) are not in the
ledger quantity; the snapshot anchor covers them once the broker reports the position.
Allocation, gain, returns and FIFO P&L (WI-17) build on these valuations in
:mod:`app.portfolio.analytics`.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import func, select, tuple_
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.orm import Session

from app.ingestion.models import SourceFile
from app.ledger.enums import AccountSubtype, EntryStatus
from app.ledger.models import Account, BalanceSnapshot, JournalEntry, Posting
from app.market_data.fx import CurrencyPair, FxObservation, RateBasis, kinds_for
from app.market_data.fx_store import load_as_of_candidates
from app.market_data.models import SecurityPrice
from app.market_data.price_store import load_price_candidates, to_price_observation
from app.market_data.prices import DEFAULT_PRICE_STALE_AFTER_DAYS, PriceObservation
from app.portfolio.models import Instrument, PositionSnapshot, ValuationItem, ValuationRun
from app.portfolio.valuation import (
    CashInput,
    CashSnapshotRef,
    PositionInput,
    SnapshotRef,
    ValuationInputs,
    ValuationResult,
    value_portfolio,
)

_COUNTED = (EntryStatus.POSTED, EntryStatus.REVERSED)


def _accounts(session: Session, ws: uuid.UUID, subtype: AccountSubtype) -> dict[uuid.UUID, Account]:
    rows = session.scalars(
        select(Account).where(Account.workspace_id == ws, Account.subtype == subtype)
    ).all()
    return {a.id: a for a in rows}


def _posted(ws: uuid.UUID, day: date) -> tuple[object, ...]:
    return (
        Posting.workspace_id == ws,
        JournalEntry.status.in_(_COUNTED),
        JournalEntry.effective_date <= day,
    )


def _join_entry() -> object:
    return (JournalEntry.workspace_id == Posting.workspace_id) & (
        JournalEntry.id == Posting.entry_id
    )


def ledger_quantities(
    session: Session, ws: uuid.UUID, account_ids: Iterable[uuid.UUID], day: date
) -> dict[tuple[uuid.UUID, uuid.UUID], Decimal]:
    """Posted signed quantity per (account, instrument) through ``day``."""
    ids = list(account_ids)
    if not ids:
        return {}
    rows = session.execute(
        select(Posting.account_id, Posting.instrument_id, func.sum(Posting.signed_quantity))
        .join(JournalEntry, _join_entry())  # type: ignore[arg-type]
        .where(
            *_posted(ws, day),  # type: ignore[arg-type]
            Posting.account_id.in_(ids),
            Posting.instrument_id.is_not(None),
        )
        .group_by(Posting.account_id, Posting.instrument_id)
    )
    return {(a, i): Decimal(q) for a, i, q in rows if i is not None and q is not None}


def ledger_balances(
    session: Session, ws: uuid.UUID, account_ids: Iterable[uuid.UUID], day: date
) -> dict[uuid.UUID, Decimal]:
    """Posted signed native balance per account through ``day`` (accounts with postings)."""
    ids = list(account_ids)
    if not ids:
        return {}
    rows = session.execute(
        select(Posting.account_id, func.sum(Posting.signed_amount_native))
        .join(JournalEntry, _join_entry())  # type: ignore[arg-type]
        .where(*_posted(ws, day), Posting.account_id.in_(ids))  # type: ignore[arg-type]
        .group_by(Posting.account_id)
    )
    return {a: Decimal(v) for a, v in rows}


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


def load_fx_for(
    session: Session, currencies: Iterable[str], reporting_currency: str, as_of: date
) -> list[FxObservation]:
    out: list[FxObservation] = []
    for ccy in sorted(set(currencies) - {reporting_currency}):
        out += load_as_of_candidates(
            session, CurrencyPair(ccy, reporting_currency), as_of, kinds_for(RateBasis.REFERENCE)
        )
    return out


def gather_inputs(
    session: Session,
    ws: uuid.UUID,
    as_of: date,
    reporting_currency: str,
    *,
    price_stale_after_days: int = DEFAULT_PRICE_STALE_AFTER_DAYS,
    fx_stale_after_days: int = 5,
) -> ValuationInputs:
    security = _accounts(session, ws, AccountSubtype.BROKER_SECURITY)
    cash_accounts = _accounts(session, ws, AccountSubtype.BROKER_CASH)
    quantities = ledger_quantities(session, ws, security, as_of)
    snapshots = _latest_snapshots(session, ws, list(security), as_of)
    keys = set(quantities) | set(snapshots)
    instruments = {
        i.id: i
        for i in session.scalars(
            select(Instrument).where(Instrument.id.in_(list({i for _, i in keys})))
        ).all()
    }
    at_snapshot: dict[date, dict[tuple[uuid.UUID, uuid.UUID], Decimal]] = {}
    for day in {s.as_of_date for s in snapshots.values()}:
        at_snapshot[day] = ledger_quantities(session, ws, security, day)
    positions = []
    for key in sorted(keys, key=lambda k: (str(k[0]), str(k[1]))):
        account_id, instrument_id = key
        snap = snapshots.get(key)
        instrument = instruments[instrument_id]
        positions.append(
            PositionInput(
                account_id=account_id,
                instrument_id=instrument_id,
                ledger_quantity=quantities.get(key, Decimal(0)),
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

    balances = ledger_balances(session, ws, cash_accounts, as_of)
    cash_snaps = _latest_cash_snapshots(session, ws, cash_accounts, as_of)
    cash = []
    for account_id in sorted(set(balances) | set(cash_snaps), key=str):
        account = cash_accounts[account_id]
        if account.currency is None:  # pragma: no cover - broker cash accounts have a currency
            continue
        snap_row = cash_snaps.get(account_id)
        cash_snapshot = None
        if snap_row is not None:
            at = ledger_balances(session, ws, [account_id], snap_row.as_of_date)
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
    fx = load_fx_for(session, currencies, reporting_currency, as_of)
    return ValuationInputs(
        as_of=as_of,
        reporting_currency=reporting_currency,
        positions=positions,
        cash=cash,
        prices=unique_prices,
        fx=fx,
        price_stale_after_days=price_stale_after_days,
        fx_stale_after_days=fx_stale_after_days,
    )


def compute_valuation(
    session: Session,
    ws: uuid.UUID,
    as_of: date,
    reporting_currency: str,
    *,
    price_stale_after_days: int = DEFAULT_PRICE_STALE_AFTER_DAYS,
    fx_stale_after_days: int = 5,
) -> ValuationResult:
    """Read-only valuation (nothing persisted)."""
    return value_portfolio(
        gather_inputs(
            session,
            ws,
            as_of,
            reporting_currency,
            price_stale_after_days=price_stale_after_days,
            fx_stale_after_days=fx_stale_after_days,
        )
    )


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
        coverage=result.coverage(),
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


def create_valuation_run(
    session: Session,
    ws: uuid.UUID,
    as_of: date,
    reporting_currency: str,
    *,
    price_stale_after_days: int = DEFAULT_PRICE_STALE_AFTER_DAYS,
    fx_stale_after_days: int = 5,
) -> PersistedRun:
    result = compute_valuation(
        session,
        ws,
        as_of,
        reporting_currency,
        price_stale_after_days=price_stale_after_days,
        fx_stale_after_days=fx_stale_after_days,
    )
    return persist_valuation(session, ws, result)
