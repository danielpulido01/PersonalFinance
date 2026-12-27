"""Approve an IBKR import batch: ledger entries, broker events, lots, snapshots, reconciliation.

Called by :func:`app.ingestion.approval.approve_import` (after the batch lock, replay and
revision checks) for batches staged by :mod:`app.ingestion.broker_staging`. Runs in the
caller's transaction; any error rolls everything back.

Steps:

1. Serialize per broker account alias, re-classify duplicates (stable IDs) and stop with
   ``review_changed`` if another import changed the picture; resolve row decisions.
2. Resolve instruments in the shared registry (:mod:`app.portfolio.instruments`). Broker
   accounts are created on demand per alias: one ``broker_cash`` and one ``broker_security``
   account **per currency** (labels never contain the raw account number).
3. Anchor a non-zero reported starting cash as an opening balance (only when the cash account
   has no postings yet; never income).
4. For each accepted event in date order: insert ``source_event`` (namespace ``ibkr_trade`` /
   ``ibkr_cash`` / ``ibkr_corporate_action``, external ID scoped to the account) and
   ``broker_event``; then post its entry (:mod:`app.portfolio.broker_journal`) or keep it for
   review (``needs_review`` with a reason) when posting would fabricate something:
   ``unknown_basis`` sells, ``unsupported_corporate_action`` rows, trades of instruments
   blocked by such an action, ``instrument_conflict``. Buys open a ``cost_lot``; sells consume
   lots FIFO into ``lot_disposal`` rows (an unknown-basis lot covers quantity sold beyond the
   imported history, so incomplete basis is explicit).
5. Persist reported ``position_snapshot`` and broker cash ``balance_snapshot`` rows (unique per
   source file, so a repeated import is a no-op) and reconcile computed positions and ledger
   cash against them (:mod:`app.portfolio.reconcile`). The batch ends ``reconciled``,
   ``discrepancy`` or stays ``posted`` (unverified/blocked).

Known limitations (MVP):

* One ``fx_rate_id`` per approval is used for every non-book currency and event date. A report
  with two foreign currencies, or with events dated before that rate, fails loudly as a whole
  (``fx_rate_pair_mismatch`` / ``fx_rate_after_event``); per-(currency, date) lookup from the
  WI-10 store is future work. Commission legs use the rate of their own currency.
* A sell that is only partly covered by known lots still consumes those known lots (their
  ``remaining_quantity`` is reduced and ``lot_disposal`` rows are written) while the event is
  kept for review unposted. The ledger security account therefore still carries their value
  and quantity; the later basis-resolution flow must post against the existing disposals and
  must not consume the lots again.
* Opening cash is anchored only while the cash account has no postings, and only when the
  report gives a date (``as_of`` or the period start); otherwise it is skipped. An older
  report imported after a newer one is not anchored, so its cash check shows a discrepancy.
* The instrument registry is shared across workspaces (WI-02 schema has no ``workspace_id``
  on it): fine for single-owner local use, a privacy point for any multi-tenant hosting.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.core.models import Workspace
from app.ingestion.broker_staging import (
    BrokerEvent,
    apply_broker_classification,
    broker_fingerprint,
    classify_broker_staged,
    event_from_row,
    namespace_for,
)
from app.ingestion.contracts import (
    BalanceSnapshot as ReportedBalance,
)
from app.ingestion.contracts import (
    BrokerAccount,
    BrokerCashEvent,
    BrokerTradeEvent,
    CorporateActionEvent,
    ImportIssue,
    InstrumentRef,
)
from app.ingestion.contracts import (
    PositionSnapshot as ReportedPosition,
)
from app.ingestion.enums import ImportStage, ReconciliationStatus, StagedRowStatus
from app.ingestion.models import ImportBatch, SourceEvent, StagedRow
from app.ledger.domain import DraftEntry, SourceLink
from app.ledger.enums import AccountStatus, AccountSubtype, AccountType, EntryStatus, EntryType
from app.ledger.models import Account, BalanceSnapshot, JournalEntry, Posting
from app.ledger.service import (
    _system_account,
    audit,
    post_entry,
    post_opening_balance,
    suspense_account,
)
from app.portfolio.broker_journal import (
    TradeAccounts,
    buy_postings,
    cash_event_postings,
    sell_postings,
)
from app.portfolio.instruments import resolve_instruments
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
from app.portfolio.models import PositionSnapshot as PositionSnapshotRow
from app.portfolio.reconcile import (
    PositionInput,
    ReconciliationItem,
    overall_status,
    reconcile_cash,
    reconcile_position,
)

#: ``staged_row.normalized["review_reason"]`` values of events kept for review.
REVIEW_UNKNOWN_BASIS = "unknown_basis"
REVIEW_CORPORATE_ACTION = "unsupported_corporate_action"
REVIEW_BLOCKED = "corporate_action_blocked"
REVIEW_INSTRUMENT_CONFLICT = "instrument_conflict"
REVIEW_ZERO_AMOUNT = "zero_amount"

CORPORATE_ACTION_KIND = "corporate_action"
TRADE_KINDS = ("buy", "sell")

_INCOME_KINDS = {"dividend", "payment_in_lieu"}
_TRANSFER_KINDS = {"deposit", "withdrawal"}


class BrokerApprovalError(AppError):
    pass


def is_broker_batch(batch: ImportBatch) -> bool:
    return batch.account_id is None and "broker" in batch.counters


# --------------------------------------------------------------------------- accounts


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
        if kind in _TRANSFER_KINDS:
            # Household transfer / external portfolio contribution. Confirming the transfer
            # matched with the bank side (``app.ledger.transfers``) replaces the suspense leg.
            return suspense_account(self.session, self.workspace_id, currency)
        if kind in _INCOME_KINDS:
            return self.investment_income()
        if kind == "interest_received":
            return self.interest_income()
        if kind == "withholding_tax":
            return self.taxes()
        return self.fees()  # fee, interest_paid: fee expense, never consumption


# --------------------------------------------------------------------------- helpers


@dataclass
class _Outcome:
    entry_id: uuid.UUID | None = None
    source_event_id: uuid.UUID | None = None
    review_reason: str | None = None
    #: Cash effect kept out of the ledger (needs review), per (cash account id).
    pending: dict[uuid.UUID, Decimal] = field(default_factory=dict)


def _event_currency(event: BrokerEvent, instruments: dict[str, InstrumentRef], base: str) -> str:
    if isinstance(event, BrokerTradeEvent | BrokerCashEvent) or event.currency:
        return event.currency or base
    ref = instruments.get(event.instrument_key or "")
    return (ref.currency if ref else None) or base


def _event_date(event: BrokerEvent) -> date:
    if isinstance(event, BrokerTradeEvent):
        return event.trade_date
    if isinstance(event, BrokerCashEvent):
        return event.booked_date
    return event.report_date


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


def _cash_effect(event: BrokerEvent) -> Decimal:
    if isinstance(event, BrokerTradeEvent):
        same = event.commission_currency in (None, event.currency)
        return event.proceeds + (event.commission or Decimal(0) if same else Decimal(0))
    if isinstance(event, BrokerCashEvent):
        return event.amount
    return Decimal(0)


# --------------------------------------------------------------------------- approval


@dataclass(frozen=True)
class BrokerApprovalOutcome:
    accepted: int
    skipped: int
    rejected: int
    needs_review: int
    entry_ids: tuple[uuid.UUID, ...]
    reconciliation: dict[str, Any]


class _Approver:
    def __init__(
        self,
        session: Session,
        batch: ImportBatch,
        *,
        fx_rate_id: uuid.UUID | None,
        actor: str,
    ) -> None:
        self.session = session
        self.batch = batch
        self.ws = batch.workspace_id
        self.actor = actor
        workspace = session.get(Workspace, self.ws)
        assert workspace is not None  # noqa: S101 - FK
        self.book_currency = workspace.book_currency
        self.fx_rate_id = fx_rate_id
        snap = batch.counters["broker"]
        self.accounts = [BrokerAccount.model_validate(a) for a in snap["accounts"]]
        self.instrument_refs = {
            r.key: r for r in (InstrumentRef.model_validate(i) for i in snap["instruments"])
        }
        self.positions = [ReportedPosition.model_validate(p) for p in snap["positions"]]
        self.balances = [ReportedBalance.model_validate(b) for b in snap["balances"]]
        self.issues = [ImportIssue.model_validate(i) for i in snap["issues"]]
        self.sections_reported = frozenset(snap.get("sections_reported", []))
        self.period_start = (
            date.fromisoformat(snap["period_start"]) if snap.get("period_start") else None
        )
        self.period_end = date.fromisoformat(snap["period_end"]) if snap.get("period_end") else None
        self.book = BrokerBook(session, self.ws)
        self.instrument_ids: dict[str, uuid.UUID] = {}
        self.conflicts: set[str] = set()
        #: (alias, instrument key) -> earliest unsupported corporate action date.
        self.blocked: dict[tuple[str, str], date] = {}

    # -- setup

    def base_currency(self, alias: str) -> str:
        acct = next((a for a in self.accounts if a.alias == alias), None)
        return (acct.base_currency if acct else None) or self.book_currency

    def rate_for(self, currency: str) -> uuid.UUID | None:
        return self.fx_rate_id if currency != self.book_currency else None

    def resolve_instruments(self) -> None:
        resolution = resolve_instruments(self.session, self.instrument_refs.values())
        self.instrument_ids = resolution.instrument_ids
        self.conflicts = set(resolution.conflicts)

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
                self._block(alias, key, day)

    def _block(self, alias: str, key: str, day: date) -> None:
        current = self.blocked.get((alias, key))
        if current is None or day < current:
            self.blocked[(alias, key)] = day

    def anchor_opening_cash(self) -> list[uuid.UUID]:
        entries = []
        for bal in self.balances:
            if bal.kind != "opening" or bal.account_alias is None or bal.amount == 0:
                continue
            cash = self.book.cash(bal.account_alias, bal.currency)
            has_postings = self.session.scalar(
                select(func.count())
                .select_from(Posting)
                .where(Posting.workspace_id == self.ws, Posting.account_id == cash.id)
            )
            effective_date = bal.as_of or self.period_start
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

    # -- per event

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
            source_namespace=namespace_for(event),
            external_id=event.external_id,
            row_fingerprint=fingerprint,
            occurrence=_next_occurrence(self.session, self.ws, cash.id, fingerprint),
            booked_date=_event_date(event),
            event_type=event.event_type,
            canonical_payload={
                **event.model_dump(mode="json"),
                "staged_row_id": str(row.id),
            },
        )
        self.session.add(source)
        self.session.flush()
        instrument_id = self.instrument_ids.get(event.instrument_key or "")
        if isinstance(event, BrokerTradeEvent):
            broker = BrokerEventRow(
                workspace_id=self.ws,
                source_event_id=source.id,
                instrument_id=instrument_id,
                account_id=cash.id,
                kind=event.side,
                trade_date=event.trade_date,
                settle_date=event.settle_date,
                quantity=event.quantity,
                execution_price=event.price if event.price > 0 else None,
                trade_currency=event.currency,
                proceeds=event.proceeds,
                fee=-event.commission if event.commission is not None else None,
                fee_currency=(event.commission_currency or event.currency)
                if event.commission is not None
                else None,
                external_trade_id=event.external_id,
            )
        elif isinstance(event, BrokerCashEvent):
            broker = BrokerEventRow(
                workspace_id=self.ws,
                source_event_id=source.id,
                instrument_id=instrument_id,
                account_id=cash.id,
                kind=event.kind,
                trade_date=event.booked_date,
                settle_date=event.settle_date
                if event.settle_date and event.settle_date >= event.booked_date
                else None,
                trade_currency=event.currency,
                proceeds=event.amount,
                external_trade_id=event.external_id,
            )
        else:
            broker = BrokerEventRow(
                workspace_id=self.ws,
                source_event_id=source.id,
                instrument_id=instrument_id,
                account_id=cash.id,
                kind=CORPORATE_ACTION_KIND,
                trade_date=event.report_date,
                quantity=event.quantity,
                trade_currency=currency,
                proceeds=event.amount,
                external_trade_id=event.external_id,
            )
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

    def handle(self, row: StagedRow, event: BrokerEvent) -> _Outcome:
        source, broker = self.persist(row, event)
        if isinstance(event, CorporateActionEvent):
            if event.instrument_key:
                self._block(event.account_alias, event.instrument_key, event.report_date)
            outcome = _Outcome(review_reason=REVIEW_CORPORATE_ACTION)
        elif isinstance(event, BrokerCashEvent):
            outcome = self.handle_cash(source, event)
        else:
            outcome = self.handle_trade(source, broker, event)
        outcome.source_event_id = source.id
        return outcome

    def handle_cash(self, source: SourceEvent, event: BrokerCashEvent) -> _Outcome:
        if event.amount == 0:
            return _Outcome(review_reason=REVIEW_ZERO_AMOUNT)
        cash = self.book.cash(event.account_alias, event.currency)
        counter = self.book.counter_for(event.kind, event.currency)
        entry_type = (
            EntryType.TRANSFER
            if event.kind in _TRANSFER_KINDS
            else EntryType.INCOME
            if event.kind in _INCOME_KINDS or event.kind == "interest_received"
            else EntryType.FEE
        )
        postings = cash_event_postings(
            cash_account=cash.id,
            counter_account=counter.id,
            amount=event.amount,
            currency=event.currency,
            fx_rate_id=self.rate_for(event.currency),
        )
        return _Outcome(
            entry_id=self._post(source, event.booked_date, entry_type, event.description, postings)
        )

    def handle_trade(
        self, source: SourceEvent, broker: BrokerEventRow, event: BrokerTradeEvent
    ) -> _Outcome:
        cash = self.book.cash(event.account_alias, event.currency)
        pending = {cash.id: _cash_effect(event)}
        key = event.instrument_key
        instrument_id = self.instrument_ids.get(key)
        if instrument_id is None or key in self.conflicts:
            return _Outcome(review_reason=REVIEW_INSTRUMENT_CONFLICT, pending=pending)
        blocked_from = self.blocked.get((event.account_alias, key))
        if blocked_from is not None and event.trade_date >= blocked_from:
            return _Outcome(review_reason=REVIEW_BLOCKED, pending=pending)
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
            return _Outcome(entry_id=entry)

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
            return _Outcome(review_reason=REVIEW_UNKNOWN_BASIS, pending=pending)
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
        return _Outcome(entry_id=entry)

    # -- snapshots + reconciliation

    def persist_snapshots(self) -> None:
        for pos in self.positions:
            instrument_id = self.instrument_ids.get(pos.instrument_key)
            if instrument_id is None:
                continue
            account = self.book.security(pos.account_alias, pos.currency)
            self.session.execute(
                insert(PositionSnapshotRow)
                .values(
                    workspace_id=self.ws,
                    account_id=account.id,
                    instrument_id=instrument_id,
                    as_of_date=pos.as_of,
                    quantity=pos.quantity,
                    reported_price=pos.reported_price
                    if pos.reported_price is not None and pos.reported_price > 0
                    else None,
                    currency=pos.currency,
                    reported_market_value=pos.reported_market_value,
                    source_file_id=self.batch.file_id,
                    quality="reported",
                )
                .on_conflict_do_nothing(
                    constraint="uq_position_snapshot_account_instrument_date_file"
                )
            )
        for bal in self.balances:
            if bal.account_alias is None or bal.as_of is None or bal.kind == "running":
                continue
            cash = self.book.cash(bal.account_alias, bal.currency)
            self.session.execute(
                insert(BalanceSnapshot)
                .values(
                    workspace_id=self.ws,
                    account_id=cash.id,
                    as_of_date=bal.as_of,
                    kind=bal.kind,
                    signed_amount_native=bal.amount,
                    currency=bal.currency,
                    source_file_id=self.batch.file_id,
                    quality="reported",
                )
                .on_conflict_do_nothing(constraint="uq_balance_snapshot_account_ccy_date_kind_file")
            )
        self.session.flush()

    def _section_reported(self, section: str) -> bool:
        return section in self.sections_reported

    def reconcile_positions(self, traded: set[tuple[str, str, str]]) -> list[ReconciliationItem]:
        """``traded``: (alias, instrument key, currency) touched by this report's trades."""
        positions_reported = self._section_reported("OpenPositions")
        reported: dict[tuple[str, str, str], ReportedPosition] = {
            (p.account_alias, p.instrument_key, p.currency): p for p in self.positions
        }
        items = []
        for alias, key, currency in sorted(set(reported) | traded):
            instrument_id = self.instrument_ids.get(key)
            if instrument_id is None:
                continue
            pos = reported.get((alias, key, currency))
            as_of = pos.as_of if pos else self.period_end
            security = self.book.security(alias, currency)
            prior = self.session.execute(
                select(PositionSnapshotRow.as_of_date, PositionSnapshotRow.quantity)
                .where(
                    PositionSnapshotRow.workspace_id == self.ws,
                    PositionSnapshotRow.account_id == security.id,
                    PositionSnapshotRow.instrument_id == instrument_id,
                    PositionSnapshotRow.source_file_id != self.batch.file_id,
                    PositionSnapshotRow.as_of_date < (self.period_start or as_of or date.max),
                )
                .order_by(PositionSnapshotRow.as_of_date.desc())
                .limit(1)
            ).first()
            conds = [
                BrokerEventRow.workspace_id == self.ws,
                BrokerEventRow.instrument_id == instrument_id,
                BrokerEventRow.kind.in_(TRADE_KINDS),
                BrokerEventRow.trade_currency == currency,
                Account.institution_alias == alias,
            ]
            if prior is not None:
                conds.append(BrokerEventRow.trade_date > prior.as_of_date)
            if as_of is not None:
                conds.append(BrokerEventRow.trade_date <= as_of)
            executions = [
                q
                for q in self.session.scalars(
                    select(BrokerEventRow.quantity)
                    .join(
                        Account,
                        (Account.workspace_id == BrokerEventRow.workspace_id)
                        & (Account.id == BrokerEventRow.account_id),
                    )
                    .where(*conds)
                )
                if q is not None
            ]
            opening_unknown = bool(
                self.session.scalar(
                    select(func.count())
                    .select_from(CostLot)
                    .where(
                        CostLot.workspace_id == self.ws,
                        CostLot.account_id == security.id,
                        CostLot.instrument_id == instrument_id,
                        CostLot.basis_quality == BASIS_UNKNOWN,
                        CostLot.opening_trade_id.is_(None),
                    )
                )
            )
            items.append(
                reconcile_position(
                    PositionInput(
                        account_id=security.id,
                        instrument_id=instrument_id,
                        currency=currency,
                        as_of=as_of,
                        reported=pos.quantity if pos else None,
                        opening=prior.quantity if prior is not None else None,
                        executions=executions,
                        opening_unknown=opening_unknown and prior is None,
                        corporate_action_blocked=(alias, key) in self.blocked,
                        positions_reported=positions_reported,
                    )
                )
            )
        return items

    def reconcile_cash(
        self, touched: set[tuple[str, str]], pending: dict[uuid.UUID, Decimal]
    ) -> list[ReconciliationItem]:
        closing = {
            (b.account_alias, b.currency): b
            for b in self.balances
            if b.kind == "closing" and b.account_alias is not None
        }
        cash_reported = self._section_reported("CashReport")
        items = []
        for alias, currency in sorted(set(closing) | touched):
            bal = closing.get((alias, currency))
            cash = self.book.cash(alias, currency)
            as_of = bal.as_of if bal else self.period_end
            conds = [
                Posting.workspace_id == self.ws,
                Posting.account_id == cash.id,
                JournalEntry.status.in_([EntryStatus.POSTED, EntryStatus.REVERSED]),
            ]
            if as_of is not None:
                conds.append(JournalEntry.effective_date <= as_of)
            ledger = self.session.scalar(
                select(func.coalesce(func.sum(Posting.signed_amount_native), 0))
                .join(
                    JournalEntry,
                    (JournalEntry.workspace_id == Posting.workspace_id)
                    & (JournalEntry.id == Posting.entry_id),
                )
                .where(*conds)
            )
            items.append(
                reconcile_cash(
                    account_id=cash.id,
                    currency=currency,
                    as_of=as_of,
                    reported=bal.amount if bal is not None and cash_reported else None,
                    ledger=Decimal(ledger or 0),
                    pending=pending.get(cash.id, Decimal(0)),
                )
            )
        return items


def approve_broker_batch(
    session: Session,
    batch: ImportBatch,
    rows: Sequence[StagedRow],
    actions: dict[int, str],
    *,
    fx_rate_id: uuid.UUID | None,
    actor: str,
) -> BrokerApprovalOutcome:
    """Apply resolved row actions to a locked broker batch (see module docstring)."""
    approver = _Approver(session, batch, fx_rate_id=fx_rate_id, actor=actor)
    approver.resolve_instruments()
    aliases = sorted(
        {a.alias for a in approver.accounts}
        | {r.normalized["account_alias"] for r in rows if "account_alias" in r.normalized}
    )
    approver.load_existing_blocks(aliases)
    entry_ids = approver.anchor_opening_cash()

    accepted = [r for r in rows if actions[r.row_number] == "accept"]
    events = {r.row_number: event_from_row(r) for r in accepted}
    # Corporate actions block their instrument from their date on, whatever the row order.
    for event in events.values():
        if isinstance(event, CorporateActionEvent) and event.instrument_key:
            approver._block(event.account_alias, event.instrument_key, event.report_date)
    order = sorted(
        accepted,
        key=lambda r: (_event_date(events[r.row_number]), r.row_number),
    )
    pending: dict[uuid.UUID, Decimal] = defaultdict(Decimal)
    traded: set[tuple[str, str, str]] = set()
    touched: set[tuple[str, str]] = set()
    posted = needs_review = skipped = rejected = 0
    outcomes: dict[int, _Outcome] = {}
    for row in order:
        event = events[row.row_number]
        outcome = approver.handle(row, event)
        outcomes[row.row_number] = outcome
        for account_id, amount in outcome.pending.items():
            pending[account_id] += amount
        if isinstance(event, BrokerTradeEvent):
            traded.add((event.account_alias, event.instrument_key, event.currency))
            touched.add((event.account_alias, event.currency))
        elif isinstance(event, BrokerCashEvent):
            touched.add((event.account_alias, event.currency))
    for row in rows:
        action = actions[row.row_number]
        normalized = dict(row.normalized)
        if action == "skip":
            row.status = StagedRowStatus.SKIPPED
            skipped += 1
            continue
        if action == "reject":
            if row.status != StagedRowStatus.INVALID:
                row.status = StagedRowStatus.REJECTED
            rejected += 1
            continue
        outcome = outcomes[row.row_number]
        normalized["source_event_id"] = str(outcome.source_event_id)
        if outcome.entry_id is not None:
            entry_ids.append(outcome.entry_id)
            normalized["entry_id"] = str(outcome.entry_id)
            row.status = StagedRowStatus.POSTED
            posted += 1
        else:
            normalized["review_reason"] = outcome.review_reason
            row.status = StagedRowStatus.NEEDS_REVIEW
            needs_review += 1
        row.normalized = normalized

    approver.persist_snapshots()
    items = [
        *approver.reconcile_positions(traded),
        *approver.reconcile_cash(touched, pending),
    ]
    status = overall_status(items)
    reconciliation = {"status": status, "items": [i.as_json() for i in items]}
    batch.reconciliation_status = {
        "matched": ReconciliationStatus.RECONCILED,
        "discrepancy": ReconciliationStatus.DISCREPANCY,
    }.get(status, ReconciliationStatus.UNVERIFIED)
    return BrokerApprovalOutcome(
        accepted=posted,
        skipped=skipped,
        rejected=rejected,
        needs_review=needs_review,
        entry_ids=tuple(entry_ids),
        reconciliation=reconciliation,
    )


def final_stage(reconciliation_status: ReconciliationStatus) -> ImportStage:
    if reconciliation_status == ReconciliationStatus.RECONCILED:
        return ImportStage.RECONCILED
    if reconciliation_status == ReconciliationStatus.DISCREPANCY:
        return ImportStage.DISCREPANCY
    return ImportStage.POSTED


def lock_broker_aliases(session: Session, workspace_id: uuid.UUID, aliases: Sequence[str]) -> None:
    for alias in sorted(set(aliases)):
        session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
            {"k": f"import_broker:{workspace_id}:{alias}"},
        )


def batch_aliases(batch: ImportBatch, rows: Sequence[StagedRow]) -> list[str]:
    snap = batch.counters.get("broker", {})
    return sorted(
        {a["alias"] for a in snap.get("accounts", [])}
        | {r.normalized["account_alias"] for r in rows if "account_alias" in r.normalized}
    )


def reclassify(
    session: Session, batch: ImportBatch, rows: Sequence[StagedRow]
) -> dict[int, tuple[StagedRowStatus, dict[str, Any] | None]]:
    return classify_broker_staged(session, batch, rows)


__all__ = [
    "BrokerApprovalOutcome",
    "apply_broker_classification",
    "approve_broker_batch",
    "batch_aliases",
    "final_stage",
    "is_broker_batch",
    "lock_broker_aliases",
    "reclassify",
]
