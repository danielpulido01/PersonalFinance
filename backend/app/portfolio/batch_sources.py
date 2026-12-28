"""Which approval steps an import uses, and those of broker reports.

:mod:`app.ingestion.approval` runs one procedure for every import and gets the steps that differ
from a :class:`~app.ingestion.batch_source.BatchSource`. :func:`batch_source_for` picks it; a new
kind of import adds a source there.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.ingestion.batch_source import ApprovalContext, BatchSource, PostOutcome, StatementSource
from app.ingestion.broker_staging import classify_broker_staged
from app.ingestion.review import RowClassification, advance_stage
from app.ledger.models import Account
from app.portfolio import broker_import
from app.sources.enums import StagedRowStatus
from app.sources.models import ImportBatch, StagedRow


def batch_source_for(session: Session, batch: ImportBatch) -> BatchSource:
    if broker_import.is_broker_batch(batch):
        return BrokerSource()
    account = session.get(Account, batch.account_id) if batch.account_id else None
    if account is None:  # statement batches always have one
        raise AppError("import_not_ready", "This import has no account.", status_code=409)
    return StatementSource(account)


class BrokerSource:
    """IBKR reports. Accounts per account alias, events posted in date order by
    :mod:`app.portfolio.broker_import`, which also reconciles positions and cash.

    Categories do not apply to broker events: ``accept_suggestions`` and ``category_id`` are
    accepted and have no effect (they are still part of the request digest).
    """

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
