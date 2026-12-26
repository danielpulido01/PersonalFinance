"""On-demand IBKR Flex Web Service sync job (``ibkr.flex_sync``).

``POST /api/v1/sync/ibkr`` calls :func:`request_sync`, which enqueues one job per request for
a bounded period (``resource_id`` = ``"<from>:<to>"`` ISO dates; no secret or user text). While
a sync for the workspace is queued/running, a new request returns that job instead.

The handler fetches the statement with :class:`~app.ingestion.ibkr_flex_client.IbkrFlexClient`
and hands the exact bytes to :func:`~app.ingestion.ibkr_staging.stage_ibkr_xml`, the same
staging + ``import.parse`` pipeline as a manual XML upload. The batch counters record
requested vs actual coverage under ``"sync"``. Errors map to job outcomes: expired/invalid
token, permanent faults and malformed responses fail the job (no retry); exhausted transient
attempts are retried by the queue with backoff (bounded by the job's ``max_attempts``).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import date
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.storage import StorageError, open_blob_store
from app.ingestion.errors import ImportFileError
from app.ingestion.ibkr_flex_client import (
    FlexError,
    FlexStatement,
    IbkrFlexClient,
    build_flex_client,
)
from app.ingestion.ibkr_staging import stage_ibkr_xml
from app.jobs.enums import JobState
from app.jobs.models import Job
from app.jobs.queue import enqueue
from app.jobs.registry import JobContext, PermanentJobError, RetryableJobError

SYNC_JOB_TYPE: Final = "ibkr.flex_sync"
#: IBKR Flex serves at most 365 days per request; import longer histories in bounded periods.
MAX_SYNC_DAYS: Final = 365
SYNC_MAX_ATTEMPTS: Final = 3
ACTIVE_STATES: Final = frozenset({JobState.QUEUED, JobState.RUNNING})

#: Builds the client for a job (tests replace it to inject a transport/sleep).
ClientFactory = Callable[[Settings], IbkrFlexClient]
client_factory: ClientFactory = build_flex_client


class SyncPeriodError(ValueError):
    pass


def validate_period(from_date: date, to_date: date, *, today: date) -> None:
    if from_date > to_date:
        raise SyncPeriodError("from_after_to")
    if to_date > today:
        raise SyncPeriodError("period_in_future")
    if (to_date - from_date).days + 1 > MAX_SYNC_DAYS:
        raise SyncPeriodError("period_too_long")


def period_resource(from_date: date, to_date: date) -> str:
    return f"{from_date.isoformat()}:{to_date.isoformat()}"


def parse_period(resource_id: str | None) -> tuple[date, date]:
    try:
        start, end = (resource_id or "").split(":")
        return date.fromisoformat(start), date.fromisoformat(end)
    except ValueError:
        raise PermanentJobError("job_missing_resource") from None


def active_sync(session: Session, workspace_id: uuid.UUID) -> Job | None:
    return session.scalars(
        select(Job)
        .where(
            Job.workspace_id == workspace_id,
            Job.job_type == SYNC_JOB_TYPE,
            Job.state.in_(ACTIVE_STATES),
        )
        .order_by(Job.created_at.desc())
    ).first()


def request_sync(
    session: Session, workspace_id: uuid.UUID, *, from_date: date, to_date: date
) -> tuple[Job, bool]:
    """Enqueue a sync for the period, or return the workspace's active one (``created=False``).

    The caller validates the period and that credentials are configured.
    """
    existing = active_sync(session, workspace_id)
    if existing is not None:
        return existing, False
    return enqueue(
        session,
        job_type=SYNC_JOB_TYPE,
        idempotency_key=f"{SYNC_JOB_TYPE}:{workspace_id}:{uuid.uuid4()}",
        resource_id=period_resource(from_date, to_date),
        workspace_id=workspace_id,
        max_attempts=SYNC_MAX_ATTEMPTS,
    )


def coverage(
    job_id: uuid.UUID, requested: tuple[date, date], statement: FlexStatement
) -> dict[str, Any]:
    """Requested vs actual (reported) period. Unknown is never "complete"."""
    req_from, req_to = requested
    act_from, act_to = statement.period_start, statement.period_end
    missing: list[str] = []
    if act_from is None or act_to is None:
        status = "unknown"
        missing.append("statement_period")
    else:
        if act_from > req_from:
            missing.append("period_start")
        if act_to < req_to:
            missing.append("period_end")
        status = "partial" if missing else "complete"
    return {
        "job_id": str(job_id),
        "requested_from": req_from.isoformat(),
        "requested_to": req_to.isoformat(),
        "actual_from": act_from.isoformat() if act_from else None,
        "actual_to": act_to.isoformat() if act_to else None,
        "coverage": status,
        "missing_inputs": missing,
    }


def ibkr_sync_job(session: Session, ctx: JobContext) -> None:
    """``ibkr.flex_sync`` handler: fetch, save encrypted once, stage like a manual upload."""
    if ctx.workspace_id is None:
        raise PermanentJobError("job_missing_resource")
    requested = parse_period(ctx.resource_id)
    try:
        store = open_blob_store(ctx.settings)
    except StorageError as exc:
        raise RetryableJobError(exc.code) from None
    try:
        with client_factory(ctx.settings) as client:
            statement = client.fetch_statement(from_date=requested[0], to_date=requested[1])
    except FlexError as exc:
        if exc.retryable:
            raise RetryableJobError(exc.code) from None
        raise PermanentJobError(exc.code) from None
    try:
        stage_ibkr_xml(
            session,
            ctx.workspace_id,
            data=statement.data,
            store=store,
            max_bytes=ctx.settings.import_max_file_bytes,
            actor="worker",
            sync=coverage(ctx.job_id, requested, statement),
        )
    except ImportFileError as exc:
        raise PermanentJobError(exc.code.value) from None
