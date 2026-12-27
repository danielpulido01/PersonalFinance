"""Post the events of a broker report: source events, broker events, entries and lots.

For each accepted event :class:`BrokerPoster` inserts ``source_event`` (namespace ``ibkr_trade`` /
``ibkr_cash`` / ``ibkr_corporate_action``, external ID scoped to the account) and
``broker_event``; then it posts the entry (:mod:`app.portfolio.broker_journal`) or keeps the event
for review with a reason when posting would fabricate something (``REVIEW_*``). Buys open a
``cost_lot``; sells consume lots FIFO into ``lot_disposal`` rows (an unknown-basis lot covers
quantity sold beyond the imported history, so incomplete basis is explicit).

:mod:`app.portfolio.broker_import` decides which events to post and in which order.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.models import Workspace
from app.ingestion.broker_staging import broker_fingerprint
from app.ingestion.contracts import (
    BrokerCashEvent,
    BrokerEvent,
    BrokerReport,
    BrokerTradeEvent,
    CorporateActionEvent,
    InstrumentRef,
)
from app.ingestion.models import ImportBatch, SourceEvent, StagedRow
from app.ledger.domain import DraftEntry, SourceLink
from app.ledger.enums import EntryType
from app.ledger.models import Account, Posting
from app.ledger.opening_balances import post_opening_balance
from app.ledger.service import post_entry
from app.portfolio.broker_accounts import INCOME_KINDS, TRANSFER_KINDS, BrokerBook
from app.portfolio.broker_journal import (
    TradeAccounts,
    buy_postings,
    cash_event_postings,
    sell_postings,
)
from app.portfolio.instruments import Resolution
from app.portfolio.lots import (
    BASIS_KNOWN,
    BASIS_UNKNOWN,
    LOT_POLICY_VERSION,
    LotSlice,
    OpenLot,
    allocate_fifo,
    pro_rata,
)
from app.portfolio.models import BrokerEvent as BrokerEventRow
from app.portfolio.models import CostLot, LotDisposal

#: ``staged_row.normalized["review_reason"]`` values of events kept for review.
REVIEW_UNKNOWN_BASIS = "unknown_basis"
REVIEW_CORPORATE_ACTION = "unsupported_corporate_action"
REVIEW_BLOCKED = "corporate_action_blocked"
REVIEW_INSTRUMENT_CONFLICT = "instrument_conflict"
REVIEW_ZERO_AMOUNT = "zero_amount"

CORPORATE_ACTION_KIND = "corporate_action"


@dataclass
class PostedEvent:
    """What happened to one event: posted as ``entry_id`` or kept for ``review_reason``."""

    entry_id: uuid.UUID | None = None
    source_event_id: uuid.UUID | None = None
    review_reason: str | None = None
    #: Cash effect kept out of the ledger (needs review), per (cash account id).
    pending: dict[uuid.UUID, Decimal] = field(default_factory=dict)


def _event_currency(event: BrokerEvent, instruments: dict[str, InstrumentRef], base: str) -> str:
    if event.currency:
        return event.currency
    ref = instruments.get(event.instrument_key or "")
    return (ref.currency if ref else None) or base


def _next_occurrence(
    session: Session, workspace_id: uuid.UUID, account_id: uuid.UUID, fingerprint: str
) -> int:
    current = session.scalar(
        select(func.max(SourceEvent.occurrence)).where(
            SourceEvent.workspace_id == workspace_id,
            SourceEvent.account_id == account_id,
            SourceEvent.row_fingerprint == fingerprint,
        )
    )
    return int(current or 0) + 1


def _open_lots(
    session: Session, workspace_id: uuid.UUID, account_id: uuid.UUID, instrument_id: uuid.UUID
) -> list[tuple[CostLot, OpenLot]]:
    lots = list(
        session.scalars(
            select(CostLot)
            .where(
                CostLot.workspace_id == workspace_id,
                CostLot.account_id == account_id,
                CostLot.instrument_id == instrument_id,
                CostLot.remaining_quantity > 0,
            )
            .order_by(CostLot.acquired_date.asc().nulls_first(), CostLot.id)
            .with_for_update()
        )
    )
    out = []
    for lot in lots:
        cost_remaining: Decimal | None = None
        if lot.cost_native is not None:
            allocated = session.scalar(
                select(func.coalesce(func.sum(LotDisposal.allocated_cost_native), 0)).where(
                    LotDisposal.workspace_id == workspace_id, LotDisposal.lot_id == lot.id
                )
            )
            cost_remaining = lot.cost_native - Decimal(allocated or 0)
        out.append((lot, OpenLot(lot.id, lot.remaining_quantity, cost_remaining)))
    return out


def _cash_effect(event: BrokerTradeEvent) -> Decimal:
    same = event.commission_currency in (None, event.currency)
    return event.proceeds + (event.commission or Decimal(0) if same else Decimal(0))


class BrokerPoster:
    def __init__(
        self,
        session: Session,
        batch: ImportBatch,
        report: BrokerReport,
        book: BrokerBook,
        instruments: Resolution,
        *,
        fx_rate_id: uuid.UUID | None,
        actor: str,
    ) -> None:
        self.session = session
        self.batch = batch
        self.report = report
        self.ws = batch.workspace_id
        self.actor = actor
        workspace = session.get(Workspace, self.ws)
        assert workspace is not None  # noqa: S101 - FK
        self.book_currency = workspace.book_currency
        self.fx_rate_id = fx_rate_id
        self.instrument_refs = {r.key: r for r in report.instruments}
        self.book = book
        self.instrument_ids = instruments.instrument_ids
        self.conflicts = frozenset(instruments.conflicts)
        #: (alias, instrument key) -> earliest unsupported corporate action date.
        self.blocked: dict[tuple[str, str], date] = {}

    def base_currency(self, alias: str) -> str:
        acct = next((a for a in self.report.accounts if a.alias == alias), None)
        return (acct.base_currency if acct else None) or self.book_currency

    def rate_for(self, currency: str) -> uuid.UUID | None:
        return self.fx_rate_id if currency != self.book_currency else None

    def load_existing_blocks(self, aliases: Sequence[str]) -> None:
        rows = self.session.execute(
            select(
                Account.institution_alias, BrokerEventRow.instrument_id, BrokerEventRow.trade_date
            )
            .join(
                Account,
                (Account.workspace_id == BrokerEventRow.workspace_id)
                & (Account.id == BrokerEventRow.account_id),
            )
            .where(
                BrokerEventRow.workspace_id == self.ws,
                BrokerEventRow.kind == CORPORATE_ACTION_KIND,
                Account.institution_alias.in_(list(aliases)),
            )
        )
        keys = {v: k for k, v in self.instrument_ids.items()}
        for alias, instrument_id, day in rows:
            key = keys.get(instrument_id) if instrument_id is not None else None
            if alias and key:
                self.block(alias, key, day)

    def block(self, alias: str, key: str, day: date) -> None:
        current = self.blocked.get((alias, key))
        if current is None or day < current:
            self.blocked[(alias, key)] = day

    def anchor_opening_cash(self) -> list[uuid.UUID]:
        entries = []
        for bal in self.report.balances:
            if bal.kind != "opening" or bal.account_alias is None or bal.amount == 0:
                continue
            cash = self.book.cash(bal.account_alias, bal.currency)
            has_postings = self.session.scalar(
                select(func.count())
                .select_from(Posting)
                .where(Posting.workspace_id == self.ws, Posting.account_id == cash.id)
            )
            effective_date = bal.as_of or self.report.period_start
            if has_postings or effective_date is None:
                # No date to anchor at: skip it (the cash check then shows it) rather than
                # inventing one.
                continue
            entry = post_opening_balance(
                self.session,
                self.ws,
                cash,
                balance=bal.amount,
                effective_date=effective_date,
                fx_rate_id=self.rate_for(bal.currency),
                actor=self.actor,
            )
            entries.append(entry.id)
        return entries

    def persist(self, row: StagedRow, event: BrokerEvent) -> tuple[SourceEvent, BrokerEventRow]:
        currency = _event_currency(
            event, self.instrument_refs, self.base_currency(event.account_alias)
        )
        cash = self.book.cash(event.account_alias, currency)
        fingerprint = row.fingerprint or broker_fingerprint(event)
        source = SourceEvent(
            workspace_id=self.ws,
            account_id=cash.id,
            import_batch_id=self.batch.id,
            source_namespace=event.namespace,
            external_id=event.external_id,
            row_fingerprint=fingerprint,
            occurrence=_next_occurrence(self.session, self.ws, cash.id, fingerprint),
            booked_date=event.event_date,
            event_type=event.event_type,
            canonical_payload={
                **event.model_dump(mode="json"),
                "staged_row_id": str(row.id),
            },
        )
        self.session.add(source)
        self.session.flush()
        broker = BrokerEventRow(
            workspace_id=self.ws,
            source_event_id=source.id,
            instrument_id=self.instrument_ids.get(event.instrument_key or ""),
            account_id=cash.id,
            kind=event.kind_code,
            trade_date=event.event_date,
            quantity=event.units,
            trade_currency=currency,
            proceeds=event.cash_amount,
            external_trade_id=event.external_id,
        )
        if isinstance(event, BrokerTradeEvent):
            broker.settle_date = event.settle_date
            broker.execution_price = event.price if event.price > 0 else None
            if event.commission is not None:
                broker.fee = -event.commission
                broker.fee_currency = event.commission_currency or event.currency
        elif isinstance(event, BrokerCashEvent):
            if event.settle_date and event.settle_date >= event.booked_date:
                broker.settle_date = event.settle_date
        else:
            broker.kind = CORPORATE_ACTION_KIND  # not the action type of the report
        self.session.add(broker)
        self.session.flush()
        return source, broker

    def _post(
        self,
        source: SourceEvent,
        event_date: date,
        kind: str,
        description: str | None,
        postings: Any,
    ) -> uuid.UUID:
        result = post_entry(
            self.session,
            self.ws,
            DraftEntry(
                effective_date=event_date,
                type=kind,
                description=description,
                postings=postings,
                sources=(SourceLink(source.id),),
                idempotency_key=f"broker:{source.id}",
            ),
            actor=self.actor,
        )
        return result.entry.id

    def handle(self, row: StagedRow, event: BrokerEvent) -> PostedEvent:
        source, broker = self.persist(row, event)
        if isinstance(event, CorporateActionEvent):
            if event.instrument_key:
                self.block(event.account_alias, event.instrument_key, event.report_date)
            outcome = PostedEvent(review_reason=REVIEW_CORPORATE_ACTION)
        elif isinstance(event, BrokerCashEvent):
            outcome = self.handle_cash(source, event)
        else:
            outcome = self.handle_trade(source, broker, event)
        outcome.source_event_id = source.id
        return outcome

    def handle_cash(self, source: SourceEvent, event: BrokerCashEvent) -> PostedEvent:
        if event.amount == 0:
            return PostedEvent(review_reason=REVIEW_ZERO_AMOUNT)
        cash = self.book.cash(event.account_alias, event.currency)
        counter = self.book.counter_for(event.kind, event.currency)
        entry_type = (
            EntryType.TRANSFER
            if event.kind in TRANSFER_KINDS
            else EntryType.INCOME
            if event.kind in INCOME_KINDS or event.kind == "interest_received"
            else EntryType.FEE
        )
        postings = cash_event_postings(
            cash_account=cash.id,
            counter_account=counter.id,
            amount=event.amount,
            currency=event.currency,
            fx_rate_id=self.rate_for(event.currency),
        )
        return PostedEvent(
            entry_id=self._post(source, event.booked_date, entry_type, event.description, postings)
        )

    def handle_trade(
        self, source: SourceEvent, broker: BrokerEventRow, event: BrokerTradeEvent
    ) -> PostedEvent:
        cash = self.book.cash(event.account_alias, event.currency)
        pending = {cash.id: _cash_effect(event)}
        key = event.instrument_key
        instrument_id = self.instrument_ids.get(key)
        if instrument_id is None or key in self.conflicts:
            return PostedEvent(review_reason=REVIEW_INSTRUMENT_CONFLICT, pending=pending)
        blocked_from = self.blocked.get((event.account_alias, key))
        if blocked_from is not None and event.trade_date >= blocked_from:
            return PostedEvent(review_reason=REVIEW_BLOCKED, pending=pending)
        security = self.book.security(event.account_alias, event.currency)
        commission_ccy = event.commission_currency or event.currency
        accounts = TradeAccounts(
            cash=cash.id,
            security=security.id,
            fees=self.book.fees().id,
            realized=self.book.realized().id,
            commission_cash=self.book.cash(event.account_alias, commission_ccy).id,
        )
        rate = self.rate_for(event.currency)
        description = f"{event.side.upper()} {event.instrument_key}"
        if event.side == "buy":
            cost = -event.proceeds
            self.session.add(
                CostLot(
                    workspace_id=self.ws,
                    account_id=security.id,
                    instrument_id=instrument_id,
                    opening_trade_id=broker.id,
                    acquired_date=event.trade_date,
                    original_quantity=event.quantity,
                    remaining_quantity=event.quantity,
                    cost_native=cost,
                    currency=event.currency,
                    cost_book=cost if event.currency == self.book_currency else None,
                    basis_quality=BASIS_KNOWN,
                )
            )
            postings = buy_postings(
                accounts=accounts,
                instrument_id=instrument_id,
                quantity=event.quantity,
                proceeds=event.proceeds,
                currency=event.currency,
                commission=event.commission,
                commission_currency=commission_ccy,
                fx_rate_id=rate,
                commission_fx_rate_id=self.rate_for(commission_ccy),
            )
            entry = self._post(source, event.trade_date, EntryType.TRADE, description, postings)
            return PostedEvent(entry_id=entry)

        qty = -event.quantity
        lots = _open_lots(self.session, self.ws, security.id, instrument_id)
        allocation = allocate_fifo([o for _, o in lots], qty)
        by_id = {lot.id: lot for lot, _ in lots}
        slices = list(allocation.slices)
        if allocation.shortfall > 0:
            # Sold beyond the imported history: the opening lot's basis is unknown.
            unknown = CostLot(
                workspace_id=self.ws,
                account_id=security.id,
                instrument_id=instrument_id,
                opening_trade_id=None,
                acquired_date=None,
                original_quantity=allocation.shortfall,
                remaining_quantity=allocation.shortfall,
                cost_native=None,
                currency=event.currency,
                cost_book=None,
                basis_quality=BASIS_UNKNOWN,
            )
            self.session.add(unknown)
            self.session.flush()
            by_id[unknown.id] = unknown
            slices.append(LotSlice(unknown.id, allocation.shortfall, None))
        weights = [s.quantity for s in slices]
        proceeds_parts = pro_rata(event.proceeds, weights)
        fee_total = -event.commission if event.commission is not None else Decimal(0)
        fee_parts = pro_rata(fee_total, weights)
        for s, proceeds_part, fee_part in zip(slices, proceeds_parts, fee_parts, strict=True):
            lot = by_id[s.lot_id]
            lot.remaining_quantity = lot.remaining_quantity - s.quantity
            self.session.add(
                LotDisposal(
                    workspace_id=self.ws,
                    lot_id=s.lot_id,
                    closing_trade_id=broker.id,
                    quantity=s.quantity,
                    proceeds_native=proceeds_part,
                    allocated_cost_native=s.allocated_cost,
                    fee_native=fee_part,
                    proceeds_book=proceeds_part if event.currency == self.book_currency else None,
                    policy_version=LOT_POLICY_VERSION,
                )
            )
        self.session.flush()
        carrying = allocation.allocated_cost
        if carrying is None:
            # Unknown basis: keep the event for review, never post a fabricated gain.
            return PostedEvent(review_reason=REVIEW_UNKNOWN_BASIS, pending=pending)
        postings = sell_postings(
            accounts=accounts,
            instrument_id=instrument_id,
            quantity=event.quantity,
            proceeds=event.proceeds,
            carrying_value=carrying,
            currency=event.currency,
            commission=event.commission,
            commission_currency=commission_ccy,
            fx_rate_id=rate,
            commission_fx_rate_id=self.rate_for(commission_ccy),
        )
        entry = self._post(source, event.trade_date, EntryType.TRADE, description, postings)
        return PostedEvent(entry_id=entry)
