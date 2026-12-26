"""Approve a reviewed import batch: create source events and post journal entries atomically.

Runs in the caller's transaction (blueprint section 4, step 6; section 7 ``POST
/imports/{id}/approve``):

1. Lock the batch (``FOR UPDATE``). A batch that was already approved with the same request is
   an idempotent replay (the stored outcome is returned, nothing new is written); a different
   request is ``already_approved`` (409). The request's ``revision`` must equal the batch's
   current revision (optimistic concurrency, else ``revision_conflict``).
2. Lock the account's import lane and re-run duplicate classification against the current
   events. If another batch was approved in the meantime and the review picture changed, the
   approval stops with :class:`ReviewChangedError`; the caller persists the refreshed review
   (:func:`refresh_review`, which bumps the revision) and the owner reviews again.
3. Apply decisions. Defaults: ``valid`` rows are accepted, exact stable-ID ``duplicate`` rows are
   skipped, ``invalid`` rows are rejected. ``duplicate_candidate`` rows need an explicit
   decision (``accept`` as a new occurrence, or ``skip``/``reject``).
4. For each accepted row: insert the ``source_event`` (next free occurrence for its
   fingerprint) and post a balanced entry through the WI-07 posting service: the statement
   account against the review/suspense account in the same currency (``TODO(WI-09)``: category
   rules replace the suspense leg). Entry idempotency keys are ``import:<batch>:row:<n>``.
5. ``validated|review_required -> approved -> posted``; counters record accepted/skipped/
   rejected. Rejected/skipped/invalid rows stay visible with their status.
6. (WI-08) Propose internal transfer candidates for the new events
   (:func:`app.ledger.transfers.propose_transfers`) and reconcile the statement balances
   (:func:`app.ledger.reconciliation.reconcile_import`): ``posted -> reconciled|discrepancy``.

Any error (e.g. ``fx_rate_required`` for a non-book-currency account without ``fx_rate_id``)
raises, so the caller's transaction rolls back and nothing is written.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.core.models import Workspace
from app.ingestion.enums import ImportStage, StagedRowStatus, can_transition
from app.ingestion.models import ImportBatch, SourceEvent, StagedRow
from app.ingestion.staging import (
    CASH_EVENT_TYPE,
    CLASSIFIABLE,
    STATEMENT_NAMESPACE,
    apply_classification,
    classify_staged,
    counters_for,
    lock_account_imports,
    lock_batch,
    review_stage,
)
from app.ledger.domain import DraftEntry, DraftPosting, SourceLink
from app.ledger.models import Account
from app.ledger.reconciliation import reconcile_import
from app.ledger.service import audit, post_entry, suspense_account
from app.ledger.transfers import DEFAULT_WINDOW_BUSINESS_DAYS, propose_transfers

Action = Literal["accept", "skip", "reject"]

ALLOWED_ACTIONS: dict[StagedRowStatus, frozenset[str]] = {
    StagedRowStatus.VALID: frozenset({"accept", "reject"}),
    StagedRowStatus.DUPLICATE_CANDIDATE: frozenset({"accept", "skip", "reject"}),
    StagedRowStatus.DUPLICATE: frozenset({"skip", "reject"}),
    StagedRowStatus.INVALID: frozenset({"reject"}),
}
DEFAULT_ACTIONS: dict[StagedRowStatus, str | None] = {
    StagedRowStatus.VALID: "accept",
    StagedRowStatus.DUPLICATE_CANDIDATE: None,  # explicit decision required
    StagedRowStatus.DUPLICATE: "skip",
    StagedRowStatus.INVALID: "reject",
}
APPROVABLE = frozenset({ImportStage.VALIDATED, ImportStage.REVIEW_REQUIRED})
DONE = frozenset(
    {ImportStage.APPROVED, ImportStage.POSTED, ImportStage.RECONCILED, ImportStage.DISCREPANCY}
)


@dataclass(frozen=True)
class RowDecision:
    row_number: int
    action: Action


@dataclass(frozen=True)
class ApprovalResult:
    batch: ImportBatch
    accepted: int
    skipped: int
    rejected: int
    entry_ids: tuple[uuid.UUID, ...]
    replayed: bool


class ReviewChangedError(AppError):
    def __init__(self) -> None:
        super().__init__(
            "review_changed",
            "Other imports changed the duplicate review of this batch; review it again.",
            status_code=409,
        )


def _err(code: str, message: str, *, status: int = 422, field: str | None = None) -> AppError:
    return AppError(code, message, status_code=status, field=field)


def request_digest(
    revision: int, decisions: Sequence[RowDecision], fx_rate_id: uuid.UUID | None
) -> str:
    payload = {
        "revision": revision,
        "decisions": sorted((d.row_number, d.action) for d in decisions),
        "fx_rate_id": str(fx_rate_id) if fx_rate_id else None,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def resolve_actions(rows: Sequence[StagedRow], decisions: Sequence[RowDecision]) -> dict[int, str]:
    """Validate decisions against row statuses and fill defaults (pure; raises 422)."""
    by_number = {r.row_number: r for r in rows}
    explicit: dict[int, str] = {}
    for i, d in enumerate(decisions):
        if d.row_number in explicit:
            raise _err(
                "duplicate_decision", "A row has more than one decision.", field=f"decisions.{i}"
            )
        row = by_number.get(d.row_number)
        if row is None:
            raise _err(
                "unknown_row",
                "A decision names a row that is not in this import.",
                field=f"decisions.{i}",
            )
        allowed = ALLOWED_ACTIONS.get(StagedRowStatus(row.status), frozenset())
        if d.action not in allowed:
            raise _err(
                "invalid_decision",
                "This decision is not allowed for the row's status.",
                field=f"decisions.{i}",
            )
        explicit[d.row_number] = d.action
    actions: dict[int, str] = {}
    missing: list[int] = []
    for row in rows:
        action = explicit.get(row.row_number) or DEFAULT_ACTIONS.get(StagedRowStatus(row.status))
        if action is None:
            missing.append(row.row_number)
        else:
            actions[row.row_number] = action
    if missing:
        raise _err(
            "decision_required",
            "Every duplicate candidate needs an explicit accept/skip/reject decision.",
            field="decisions",
        )
    return actions


def _stored_result(batch: ImportBatch, *, replayed: bool) -> ApprovalResult:
    approval = batch.counters.get("approval", {})
    return ApprovalResult(
        batch=batch,
        accepted=int(approval.get("accepted", 0)),
        skipped=int(approval.get("skipped", 0)),
        rejected=int(approval.get("rejected", 0)),
        entry_ids=tuple(uuid.UUID(x) for x in approval.get("entry_ids", [])),
        replayed=replayed,
    )


def _next_occurrences(
    session: Session, workspace_id: uuid.UUID, account_id: uuid.UUID, fingerprints: set[str]
) -> dict[str, int]:
    if not fingerprints:
        return {}
    rows = session.execute(
        select(SourceEvent.row_fingerprint, func.max(SourceEvent.occurrence))
        .where(
            SourceEvent.workspace_id == workspace_id,
            SourceEvent.account_id == account_id,
            SourceEvent.row_fingerprint.in_(sorted(fingerprints)),
        )
        .group_by(SourceEvent.row_fingerprint)
    )
    return {fp: int(mx) for fp, mx in rows}


def _canonical_payload(row: StagedRow) -> dict[str, Any]:
    n = row.normalized
    keys = (
        "booked_date",
        "value_date",
        "amount",
        "currency",
        "description",
        "original_description",
        "reference",
    )
    return {k: n.get(k) for k in keys} | {
        "staged_row_id": str(row.id),
        "row_number": row.row_number,
    }


def refresh_review(session: Session, workspace_id: uuid.UUID, batch_id: uuid.UUID) -> ImportBatch:
    """Re-run duplicate classification of an unapproved batch; bump the revision if it changed."""
    batch = lock_batch(session, workspace_id, batch_id)
    if batch.status not in APPROVABLE or batch.account_id is None:
        return batch
    lock_account_imports(session, workspace_id, batch.account_id)
    rows = _rows(session, batch)
    if apply_classification(rows, classify_staged(session, batch, rows)):
        counts = counters_for(rows)
        batch.counters = {**batch.counters, **counts}
        batch.status = review_stage(counts)
        batch.revision += 1
        audit(
            session,
            workspace_id,
            "import_batch.review_refreshed",
            "import_batch",
            batch.id,
            actor="system",
        )
        session.flush()
    return batch


def _rows(session: Session, batch: ImportBatch) -> list[StagedRow]:
    return list(
        session.scalars(
            select(StagedRow)
            .where(StagedRow.workspace_id == batch.workspace_id, StagedRow.batch_id == batch.id)
            .order_by(StagedRow.row_number)
        )
    )


def approve_import(
    session: Session,
    workspace_id: uuid.UUID,
    batch_id: uuid.UUID,
    *,
    revision: int,
    decisions: Sequence[RowDecision],
    fx_rate_id: uuid.UUID | None = None,
    actor: str = "owner",
    transfer_window_business_days: int = DEFAULT_WINDOW_BUSINESS_DAYS,
) -> ApprovalResult:
    """Approve and post the batch in the caller's transaction (see module docstring)."""
    batch = lock_batch(session, workspace_id, batch_id)
    digest = request_digest(revision, decisions, fx_rate_id)
    if batch.status in DONE:
        if batch.counters.get("approval", {}).get("digest") == digest:
            return _stored_result(batch, replayed=True)
        raise _err("already_approved", "This import was already approved.", status=409)
    if batch.status not in APPROVABLE:
        raise _err(
            "import_not_ready", "This import cannot be approved in its current state.", status=409
        )
    if revision != batch.revision:
        raise _err(
            "revision_conflict",
            "The import changed since it was loaded; reload it.",
            status=409,
            field="revision",
        )
    if batch.account_id is None:  # pragma: no cover - statement batches always have one
        raise _err("import_not_ready", "This import has no account.", status=409)
    account = session.get(Account, batch.account_id)
    workspace = session.get(Workspace, workspace_id)
    assert account is not None and workspace is not None  # noqa: S101 - FKs

    lock_account_imports(session, workspace_id, account.id)
    rows = _rows(session, batch)
    fresh = classify_staged(session, batch, rows)
    for row in rows:
        if row.status in CLASSIFIABLE and row.row_number in fresh:
            status, dup, _ = fresh[row.row_number]
            if status != row.status or dup != row.normalized.get("duplicate"):
                raise ReviewChangedError
    actions = resolve_actions(rows, decisions)

    accepted_rows = [r for r in rows if actions[r.row_number] == "accept"]
    next_occ = _next_occurrences(
        session, workspace_id, account.id, {r.fingerprint for r in accepted_rows if r.fingerprint}
    )
    suspense = (
        suspense_account(session, workspace_id, account.currency)
        if accepted_rows and account.currency
        else None
    )
    rate_id = fx_rate_id if account.currency != workspace.book_currency else None
    entry_ids: list[uuid.UUID] = []
    event_ids: list[uuid.UUID] = []
    skipped = rejected = 0
    for row in rows:
        action = actions[row.row_number]
        normalized = dict(row.normalized)
        if action == "skip":
            row.status = StagedRowStatus.SKIPPED
            skipped += 1
            continue
        if action == "reject":
            if row.status != StagedRowStatus.INVALID:  # invalid rows keep their status
                row.status = StagedRowStatus.REJECTED
            rejected += 1
            continue
        assert row.fingerprint is not None and suspense is not None  # noqa: S101
        occurrence = next_occ.get(row.fingerprint, 0) + 1
        next_occ[row.fingerprint] = occurrence
        event = SourceEvent(
            workspace_id=workspace_id,
            account_id=account.id,
            import_batch_id=batch.id,
            source_namespace=STATEMENT_NAMESPACE,
            external_id=row.external_id,
            row_fingerprint=row.fingerprint,
            occurrence=occurrence,
            booked_date=date.fromisoformat(normalized["booked_date"]),
            event_type=CASH_EVENT_TYPE,
            canonical_payload=_canonical_payload(row),
        )
        session.add(event)
        session.flush()
        amount = Decimal(normalized["amount"])
        currency = normalized["currency"]
        posted = post_entry(
            session,
            workspace_id,
            DraftEntry(
                effective_date=event.booked_date,
                description=normalized.get("description"),
                # Money into the statement account is a debit there; the suspense leg balances
                # it until a category/transfer is assigned. TODO(WI-09): category mapping.
                postings=(
                    DraftPosting(account.id, amount, currency, fx_rate_id=rate_id),
                    DraftPosting(suspense.id, -amount, currency, fx_rate_id=rate_id),
                ),
                sources=(SourceLink(event.id),),
                idempotency_key=f"import:{batch.id}:row:{row.row_number}",
            ),
            actor=actor,
        )
        entry_ids.append(posted.entry.id)
        event_ids.append(event.id)
        normalized["source_event_id"] = str(event.id)
        normalized["entry_id"] = str(posted.entry.id)
        row.normalized = normalized
        row.status = StagedRowStatus.POSTED

    for target in (ImportStage.APPROVED, ImportStage.POSTED):
        if not can_transition(batch.status, target):  # pragma: no cover - guarded above
            raise _err("invalid_transition", "Invalid import state transition.", status=409)
        batch.status = target
    approval = {
        "digest": digest,
        "approved_revision": revision,
        "accepted": len(entry_ids),
        "skipped": skipped,
        "rejected": rejected,
        "entry_ids": [str(e) for e in entry_ids],
    }
    batch.counters = {**batch.counters, "approval": approval}
    batch.revision += 1
    audit(session, workspace_id, "import_batch.approved", "import_batch", batch.id, actor=actor)
    session.flush()
    # WI-08: propose internal transfers for the new events (owner confirms each one), then
    # reconcile the statement balances (posted -> reconciled | discrepancy, or unverified).
    propose_transfers(
        session,
        workspace_id,
        event_ids,
        window_business_days=transfer_window_business_days,
        actor="system",
    )
    reconcile_import(session, workspace_id, batch, fx_rate_id=rate_id, actor="system")
    return _stored_result(batch, replayed=False)
