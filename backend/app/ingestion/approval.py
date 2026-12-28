"""Approve a reviewed import batch: create source events and post journal entries atomically.

Runs in the caller's transaction (blueprint section 4, step 6; section 7 ``POST
/imports/{id}/approve``):

1. Lock the batch (``FOR UPDATE``). A batch that was already approved with the same request is
   an idempotent replay (the stored outcome is returned, nothing new is written); a different
   request is ``already_approved`` (409). The request's ``revision`` must equal the batch's
   current revision (optimistic concurrency, else ``revision_conflict``).
2. Lock the import lane (one per account, or per broker account alias) and re-run duplicate
   classification against the current events. If another batch was approved in the meantime and
   the review picture changed, the approval stops with :class:`ReviewChangedError`; the caller
   persists the refreshed review (:func:`refresh_review`, which bumps the revision) and the
   owner reviews again.
3. Apply decisions. Defaults: ``valid`` rows are accepted, exact stable-ID ``duplicate`` rows are
   skipped, ``invalid`` rows are rejected. ``duplicate_candidate`` rows need an explicit
   decision (``accept`` as a new occurrence, or ``skip``/``reject``).
4. Post the accepted rows. Statements: for each accepted row, in file order, insert the
   ``source_event`` (next free occurrence for its fingerprint) and post a balanced entry through
   the WI-07 posting service: the statement account against the review/suspense account in the
   same currency. When the owner confirms a
   category for the row (an explicit ``category_id`` on its decision, or ``accept_suggestions``
   for the suggestion stored at parse time), the counter leg goes to that category's
   income/expense account instead and ``category_feedback`` is recorded (WI-09). Entry
   idempotency keys are ``import:<batch>:row:<n>``. Broker reports: see
   :mod:`app.portfolio.broker_import`; categories do not apply to them.
5. ``validated|review_required -> approved -> posted``; counters record accepted/skipped/
   rejected. Rejected/skipped/invalid rows stay visible with their status.
6. (WI-08) Propose internal transfer candidates for the new events
   (:func:`app.ledger.transfer_proposals.propose_transfers`; the owner confirms each one) and
   reconcile the reported balances: ``posted -> reconciled|discrepancy``, or still ``posted``
   when they cannot be verified.

The procedure is the same for every import. The steps that depend on the kind of import (lock,
duplicate check, posting, reconciliation) come from a
:class:`~app.ingestion.batch_source.BatchSource`, which ``source_for`` picks.

Any error (e.g. ``fx_rate_required`` for a non-book-currency account without ``fx_rate_id``)
raises, so the caller's transaction rolls back and nothing is written.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.ingestion.batch_source import (
    ApprovalContext,
    BatchSource,
    ChooseSource,
    RowDecision,
)
from app.ingestion.review import (
    RowClassification,
    advance_stage,
    apply_classification,
    audit_batch,
    counters_for,
    needs_review,
    review_changed,
)
from app.ingestion.staging import lock_batch
from app.ledger.transfer_matching import DEFAULT_WINDOW_BUSINESS_DAYS
from app.ledger.transfer_proposals import propose_transfers
from app.sources.enums import ImportStage, StagedRowStatus
from app.sources.models import ImportBatch, StagedRow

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


def request_digest(
    revision: int,
    decisions: Sequence[RowDecision],
    fx_rate_id: uuid.UUID | None,
    *,
    accept_suggestions: bool = False,
) -> str:
    payload: dict[str, Any] = {
        "revision": revision,
        "decisions": sorted((d.row_number, d.action) for d in decisions),
        "fx_rate_id": str(fx_rate_id) if fx_rate_id else None,
    }
    categories = sorted((d.row_number, str(d.category_id)) for d in decisions if d.category_id)
    if categories or accept_suggestions:  # keeps pre-WI-09 digests unchanged
        payload["categories"] = categories
        payload["accept_suggestions"] = accept_suggestions
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def resolve_actions(rows: Sequence[StagedRow], decisions: Sequence[RowDecision]) -> dict[int, str]:
    """Validate decisions against row statuses and fill defaults (pure; raises 422)."""
    by_number = {r.row_number: r for r in rows}
    explicit: dict[int, str] = {}
    for i, d in enumerate(decisions):
        if d.row_number in explicit:
            raise AppError(
                "duplicate_decision",
                "A row has more than one decision.",
                status_code=422,
                field=f"decisions.{i}",
            )
        row = by_number.get(d.row_number)
        if row is None:
            raise AppError(
                "unknown_row",
                "A decision names a row that is not in this import.",
                status_code=422,
                field=f"decisions.{i}",
            )
        allowed = ALLOWED_ACTIONS.get(StagedRowStatus(row.status), frozenset())
        if d.action not in allowed:
            raise AppError(
                "invalid_decision",
                "This decision is not allowed for the row's status.",
                status_code=422,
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
        raise AppError(
            "decision_required",
            "Every duplicate candidate needs an explicit accept/skip/reject decision.",
            status_code=422,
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


def refresh_review(
    session: Session, workspace_id: uuid.UUID, batch_id: uuid.UUID, *, source_for: ChooseSource
) -> ImportBatch:
    """Re-run duplicate classification of an unapproved batch; bump the revision if it changed."""
    batch = lock_batch(session, workspace_id, batch_id)
    if batch.status not in APPROVABLE:
        return batch
    rows, fresh = _classify_again(session, batch, source_for(session, batch))
    if apply_classification(rows, fresh):
        counts = counters_for(rows)
        batch.counters = {**batch.counters, **counts}
        # Events are only ever added, so a review never becomes unnecessary: there is no step
        # back to ``validated``.
        if needs_review(counts):
            advance_stage(batch, ImportStage.REVIEW_REQUIRED)
        batch.revision += 1
        audit_batch(session, batch, "review_refreshed", actor="system")
        session.flush()
    return batch


def _classify_again(
    session: Session, batch: ImportBatch, source: BatchSource
) -> tuple[list[StagedRow], dict[int, RowClassification]]:
    """The batch's rows and their duplicate check against the events that exist now."""
    rows = list(
        session.scalars(
            select(StagedRow)
            .where(StagedRow.workspace_id == batch.workspace_id, StagedRow.batch_id == batch.id)
            .order_by(StagedRow.row_number)
        )
    )
    source.lock(session, batch, rows)
    return rows, source.classify(session, batch, rows)


def approve_import(
    session: Session,
    workspace_id: uuid.UUID,
    batch_id: uuid.UUID,
    *,
    source_for: ChooseSource,
    revision: int,
    decisions: Sequence[RowDecision],
    fx_rate_id: uuid.UUID | None = None,
    accept_suggestions: bool = False,
    actor: str = "owner",
    transfer_window_business_days: int = DEFAULT_WINDOW_BUSINESS_DAYS,
) -> ApprovalResult:
    """Approve and post the batch in the caller's transaction (see module docstring)."""
    batch = lock_batch(session, workspace_id, batch_id)
    digest = request_digest(revision, decisions, fx_rate_id, accept_suggestions=accept_suggestions)
    if batch.status in DONE:
        if batch.counters.get("approval", {}).get("digest") == digest:
            return _stored_result(batch, replayed=True)
        raise AppError("already_approved", "This import was already approved.", status_code=409)
    if batch.status not in APPROVABLE:
        raise AppError(
            "import_not_ready",
            "This import cannot be approved in its current state.",
            status_code=409,
        )
    if revision != batch.revision:
        raise AppError(
            "revision_conflict",
            "The import changed since it was loaded; reload it.",
            status_code=409,
            field="revision",
        )
    source = source_for(session, batch)
    rows, fresh = _classify_again(session, batch, source)
    if review_changed(rows, fresh):
        raise ReviewChangedError
    actions = resolve_actions(rows, decisions)
    ctx = ApprovalContext(
        session=session,
        batch=batch,
        decisions=decisions,
        accept_suggestions=accept_suggestions,
        fx_rate_id=fx_rate_id,
        actor=actor,
    )
    outcome = source.post(ctx, rows, actions)
    advance_stage(batch, ImportStage.APPROVED)
    advance_stage(batch, ImportStage.POSTED)
    approval: dict[str, Any] = {
        "digest": digest,
        "approved_revision": revision,
        "accepted": outcome.accepted,
        "skipped": outcome.skipped,
        "rejected": outcome.rejected,
        "entry_ids": [str(e) for e in outcome.entry_ids],
    }
    if outcome.needs_review is not None:
        approval["needs_review"] = outcome.needs_review
    batch.counters = {**batch.counters, "approval": approval}
    batch.revision += 1
    audit_batch(session, batch, "approved", actor=actor)
    session.flush()
    propose_transfers(
        session,
        workspace_id,
        outcome.event_ids,
        window_business_days=transfer_window_business_days,
        actor="system",
    )
    source.finish(ctx, outcome)
    return _stored_result(batch, replayed=False)
