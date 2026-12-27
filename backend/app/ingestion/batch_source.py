"""The steps of reviewing and approving an import that depend on where it came from.

:mod:`app.ingestion.approval` runs one procedure for every import and asks a
:class:`BatchSource` for the four steps that differ:

* :class:`StatementSource` - bank and card statements. One account, rows posted in file order,
  categories may be confirmed, statement balances are reconciled afterwards.
* :class:`BrokerSource` - IBKR reports. Accounts per account alias, events posted in date order
  by :mod:`app.portfolio.broker_import`, which also reconciles positions and cash. Categories do
  not apply to broker events: ``accept_suggestions`` and ``category_id`` are accepted and have no
  effect (they are still part of the request digest).

:func:`batch_source_for` picks one. A new kind of import adds a source there.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Literal, Protocol

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.core.models import Workspace
from app.ingestion.broker_staging import classify_broker_staged
from app.ingestion.enums import StagedRowStatus
from app.ingestion.models import ImportBatch, SourceEvent, StagedRow
from app.ingestion.reconciliation import reconcile_import
from app.ingestion.review import RowClassification, advance_stage
from app.ingestion.staging import (
    CASH_EVENT_TYPE,
    STATEMENT_NAMESPACE,
    classify_staged,
    lock_account_imports,
)
from app.intelligence.categorization.ledger_mapping import counter_account_for, record_feedback
from app.intelligence.categorization.suggestions import stored_suggestion
from app.ledger.accounts import suspense_account
from app.ledger.domain import DraftEntry, DraftPosting, SourceLink
from app.ledger.models import Account, Category
from app.ledger.service import post_entry
from app.portfolio import broker_import

Action = Literal["accept", "skip", "reject"]


@dataclass(frozen=True)
class RowDecision:
    row_number: int
    action: Action
    category_id: uuid.UUID | None = None


@dataclass(frozen=True)
class ApprovalContext:
    """The locked batch and what the owner asked for."""

    session: Session
    batch: ImportBatch
    decisions: Sequence[RowDecision]
    accept_suggestions: bool
    fx_rate_id: uuid.UUID | None
    actor: str


@dataclass(frozen=True)
class PostOutcome:
    accepted: int
    skipped: int
    rejected: int
    entry_ids: tuple[uuid.UUID, ...]
    #: Posted events; transfers are proposed for them.
    event_ids: tuple[uuid.UUID, ...]
    #: Events kept for review instead of being posted (broker reports only).
    needs_review: int | None = None
    #: Position and cash checks (broker reports only).
    reconciliation: dict[str, Any] | None = None


class BatchSource(Protocol):
    def lock(self, session: Session, batch: ImportBatch, rows: Sequence[StagedRow]) -> None:
        """Serialize with other imports that could create the same events."""

    def classify(
        self, session: Session, batch: ImportBatch, rows: Sequence[StagedRow]
    ) -> dict[int, RowClassification]:
        """Fresh duplicate check of the reviewable rows, by row number."""

    def post(
        self, ctx: ApprovalContext, rows: Sequence[StagedRow], actions: dict[int, str]
    ) -> PostOutcome:
        """Create events and entries for accepted rows and set every row's final status."""

    def finish(self, ctx: ApprovalContext, outcome: PostOutcome) -> None:
        """Reconcile the posted batch: it may advance to ``reconciled`` or ``discrepancy``."""


def batch_source_for(session: Session, batch: ImportBatch) -> BatchSource:
    if broker_import.is_broker_batch(batch):
        return BrokerSource()
    account = session.get(Account, batch.account_id) if batch.account_id else None
    if account is None:  # statement batches always have one
        raise approval_error("import_not_ready", "This import has no account.", status=409)
    return StatementSource(account)


def approval_error(
    code: str, message: str, *, status: int = 422, field: str | None = None
) -> AppError:
    return AppError(code, message, status_code=status, field=field)


# --------------------------------------------------------------------------- broker reports


class BrokerSource:
    def lock(self, session: Session, batch: ImportBatch, rows: Sequence[StagedRow]) -> None:
        broker_import.lock_broker_aliases(
            session, batch.workspace_id, broker_import.batch_aliases(batch, rows)
        )

    def classify(
        self, session: Session, batch: ImportBatch, rows: Sequence[StagedRow]
    ) -> dict[int, RowClassification]:
        return classify_broker_staged(session, batch, rows)

    def post(
        self, ctx: ApprovalContext, rows: Sequence[StagedRow], actions: dict[int, str]
    ) -> PostOutcome:
        outcome = broker_import.approve_broker_batch(
            ctx.session, ctx.batch, rows, actions, fx_rate_id=ctx.fx_rate_id, actor=ctx.actor
        )
        return PostOutcome(
            accepted=outcome.accepted,
            skipped=outcome.skipped,
            rejected=outcome.rejected,
            entry_ids=outcome.entry_ids,
            event_ids=tuple(
                uuid.UUID(row.normalized["source_event_id"])
                for row in rows
                if row.status == StagedRowStatus.POSTED
            ),
            needs_review=outcome.needs_review,
            reconciliation=outcome.reconciliation,
        )

    def finish(self, ctx: ApprovalContext, outcome: PostOutcome) -> None:
        batch = ctx.batch
        batch.counters = {**batch.counters, "reconciliation": outcome.reconciliation}
        advance_stage(batch, broker_import.final_stage(batch.reconciliation_status))
        ctx.session.flush()


# --------------------------------------------------------------------------- statements


class StatementSource:
    def __init__(self, account: Account) -> None:
        self.account = account

    def lock(self, session: Session, batch: ImportBatch, rows: Sequence[StagedRow]) -> None:
        lock_account_imports(session, batch.workspace_id, self.account.id)

    def classify(
        self, session: Session, batch: ImportBatch, rows: Sequence[StagedRow]
    ) -> dict[int, RowClassification]:
        return classify_staged(session, batch, rows)

    def _rate_id(self, ctx: ApprovalContext) -> uuid.UUID | None:
        """The approval's rate, needed only outside the book currency."""
        workspace = ctx.session.get_one(Workspace, ctx.batch.workspace_id)
        return ctx.fx_rate_id if self.account.currency != workspace.book_currency else None

    def post(
        self, ctx: ApprovalContext, rows: Sequence[StagedRow], actions: dict[int, str]
    ) -> PostOutcome:
        session, batch, account = ctx.session, ctx.batch, self.account
        workspace_id = batch.workspace_id
        chosen = _chosen_categories(
            session,
            workspace_id,
            rows,
            actions,
            ctx.decisions,
            accept_suggestions=ctx.accept_suggestions,
        )
        accepted_rows = [r for r in rows if actions[r.row_number] == "accept"]
        next_occ = _next_occurrences(
            session,
            workspace_id,
            account.id,
            {r.fingerprint for r in accepted_rows if r.fingerprint},
        )
        suspense = (
            suspense_account(session, workspace_id, account.currency)
            if accepted_rows and account.currency
            else None
        )
        rate_id = self._rate_id(ctx)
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
            category = chosen.get(row.row_number)
            counter = (
                counter_account_for(session, workspace_id, category, currency)
                if category is not None
                else suspense
            )
            posted = post_entry(
                session,
                workspace_id,
                DraftEntry(
                    effective_date=event.booked_date,
                    description=normalized.get("description"),
                    # Money into the statement account is a debit there; the counter leg is the
                    # confirmed category's account, else suspense until a category is confirmed.
                    postings=(
                        DraftPosting(account.id, amount, currency, fx_rate_id=rate_id),
                        DraftPosting(
                            counter.id,
                            -amount,
                            currency,
                            fx_rate_id=rate_id,
                            category_id=category.id if category is not None else None,
                        ),
                    ),
                    sources=(SourceLink(event.id),),
                    idempotency_key=f"import:{batch.id}:row:{row.row_number}",
                ),
                actor=ctx.actor,
            )
            entry_ids.append(posted.entry.id)
            event_ids.append(event.id)
            if category is not None:
                stored = stored_suggestion(row)
                record_feedback(
                    session,
                    workspace_id,
                    event_id=event.id,
                    chosen=category.id,
                    suggested=stored[0] if stored else None,
                    suggestion_method=stored[1] if stored else None,
                    model_version=stored[2] if stored else None,
                )
                normalized["category_id"] = str(category.id)
            normalized["source_event_id"] = str(event.id)
            normalized["entry_id"] = str(posted.entry.id)
            row.normalized = normalized
            row.status = StagedRowStatus.POSTED
        return PostOutcome(
            accepted=len(entry_ids),
            skipped=skipped,
            rejected=rejected,
            entry_ids=tuple(entry_ids),
            event_ids=tuple(event_ids),
        )

    def finish(self, ctx: ApprovalContext, outcome: PostOutcome) -> None:
        reconcile_import(
            ctx.session,
            ctx.batch.workspace_id,
            ctx.batch,
            fx_rate_id=self._rate_id(ctx),
            actor="system",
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


def _chosen_categories(
    session: Session,
    workspace_id: uuid.UUID,
    rows: Sequence[StagedRow],
    actions: dict[int, str],
    decisions: Sequence[RowDecision],
    *,
    accept_suggestions: bool,
) -> dict[int, Category]:
    """Confirmed category per accepted row: explicit choice, else the stored suggestion."""
    explicit = {d.row_number: (i, d.category_id) for i, d in enumerate(decisions) if d.category_id}
    out: dict[int, Category] = {}
    for row in rows:
        if actions[row.row_number] != "accept":
            if row.row_number in explicit:
                raise approval_error(
                    "invalid_decision",
                    "Only accepted rows can be given a category.",
                    field=f"decisions.{explicit[row.row_number][0]}",
                )
            continue
        category_id: uuid.UUID | None = None
        field_name = "accept_suggestions"
        if row.row_number in explicit:
            index, category_id = explicit[row.row_number]
            field_name = f"decisions.{index}.category_id"
        elif accept_suggestions:
            stored = stored_suggestion(row)
            category_id = stored[0] if stored else None
        if category_id is None:
            continue
        category = session.get(Category, category_id)
        if category is None or category.workspace_id != workspace_id or not category.active:
            raise approval_error(
                "unknown_category", "The category does not exist or is inactive.", field=field_name
            )
        out[row.row_number] = category
    return out
