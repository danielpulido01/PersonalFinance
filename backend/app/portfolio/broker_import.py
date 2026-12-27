"""Approve an IBKR import batch: ledger entries, broker events, lots, snapshots, reconciliation.

Called by :func:`app.ingestion.approval.approve_import` (after the batch lock, replay and
revision checks) for batches staged by :mod:`app.ingestion.broker_staging`. Runs in the
caller's transaction; any error rolls everything back.

Steps:

1. (Before this module, in the shared procedure.) Serialize per broker account alias, re-classify
   duplicates (stable IDs) and stop with ``review_changed`` if another import changed the
   picture; resolve row decisions.
2. Resolve instruments in the shared registry (:mod:`app.portfolio.instruments`). Broker
   accounts are created on demand (:mod:`app.portfolio.broker_accounts`).
3. Anchor a non-zero reported starting cash as an opening balance (only when the cash account
   has no postings yet; never income).
4. Post each accepted event in date order, or keep it for review (``needs_review`` with a
   reason) when posting would fabricate something: ``unknown_basis`` sells,
   ``unsupported_corporate_action`` rows, trades of instruments blocked by such an action,
   ``instrument_conflict`` (:mod:`app.portfolio.broker_posting`).
5. Store the reported positions and cash and reconcile against them
   (:mod:`app.portfolio.broker_snapshots`). The batch ends ``reconciled``, ``discrepancy`` or
   stays ``posted`` (unverified/blocked).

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
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlalchemy.orm import Session

from app.core.db import advisory_xact_lock
from app.ingestion.broker_staging import event_from_row, stored_report
from app.ingestion.contracts import BrokerCashEvent, BrokerTradeEvent, CorporateActionEvent
from app.ingestion.enums import ImportStage, ReconciliationStatus, StagedRowStatus
from app.ingestion.models import ImportBatch, StagedRow
from app.portfolio.broker_accounts import BrokerBook
from app.portfolio.broker_posting import BrokerPoster, PostedEvent
from app.portfolio.broker_snapshots import BrokerSnapshots
from app.portfolio.instruments import resolve_instruments
from app.portfolio.reconcile import overall_status


def is_broker_batch(batch: ImportBatch) -> bool:
    return batch.account_id is None and "broker" in batch.counters


@dataclass(frozen=True)
class BrokerApprovalOutcome:
    accepted: int
    skipped: int
    rejected: int
    needs_review: int
    entry_ids: tuple[uuid.UUID, ...]
    reconciliation: dict[str, Any]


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
    report = stored_report(batch)
    book = BrokerBook(session, batch.workspace_id)
    instruments = resolve_instruments(session, {r.key: r for r in report.instruments}.values())
    poster = BrokerPoster(
        session, batch, report, book, instruments, fx_rate_id=fx_rate_id, actor=actor
    )
    aliases = sorted(
        {a.alias for a in report.accounts}
        | {r.normalized["account_alias"] for r in rows if "account_alias" in r.normalized}
    )
    poster.load_existing_blocks(aliases)
    entry_ids = poster.anchor_opening_cash()

    accepted = [r for r in rows if actions[r.row_number] == "accept"]
    events = {r.row_number: event_from_row(r) for r in accepted}
    # Corporate actions block their instrument from their date on, whatever the row order.
    for event in events.values():
        if isinstance(event, CorporateActionEvent) and event.instrument_key:
            poster.block(event.account_alias, event.instrument_key, event.report_date)
    order = sorted(
        accepted,
        key=lambda r: (events[r.row_number].event_date, r.row_number),
    )
    pending: dict[uuid.UUID, Decimal] = defaultdict(Decimal)
    traded: set[tuple[str, str, str]] = set()
    touched: set[tuple[str, str]] = set()
    posted = needs_review = skipped = rejected = 0
    outcomes: dict[int, PostedEvent] = {}
    for row in order:
        event = events[row.row_number]
        outcome = poster.handle(row, event)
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

    snapshots = BrokerSnapshots(session, batch, report, book, instruments.instrument_ids)
    snapshots.persist()
    items = [
        *snapshots.reconcile_positions(traded, poster.blocked),
        *snapshots.reconcile_cash(touched, pending),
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
        advisory_xact_lock(session, f"import_broker:{workspace_id}:{alias}")


def batch_aliases(batch: ImportBatch, rows: Sequence[StagedRow]) -> list[str]:
    return sorted(
        {a.alias for a in stored_report(batch).accounts}
        | {r.normalized["account_alias"] for r in rows if "account_alias" in r.normalized}
    )


__all__ = [
    "BrokerApprovalOutcome",
    "approve_broker_batch",
    "batch_aliases",
    "final_stage",
    "is_broker_batch",
    "lock_broker_aliases",
]
