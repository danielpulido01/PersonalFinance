"""Run claimed jobs: lease heartbeat, handler + completion in one transaction, retry on failure.

``run_job`` executes the handler and :func:`app.jobs.queue.complete` in the **same** database
transaction. If the lease was taken over meanwhile (another worker reclaimed the job after
expiry), completion is fenced out and the handler's writes roll back, so a job's effects
commit at most once even though delivery is at-least-once.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime

from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.db import transaction
from app.jobs import queue
from app.jobs.enums import JobState
from app.jobs.registry import JobContext, JobError, JobRegistry

logger = logging.getLogger("app.worker")


class LeaseLostError(Exception):
    """Completion was fenced out: another attempt owns the job now."""


class _Heartbeat:
    """Renews the lease every ``lease/3`` seconds on its own connection until stopped."""

    def __init__(
        self, factory: sessionmaker[Session], ctx: JobContext, lease_seconds: float
    ) -> None:
        self._factory = factory
        self._ctx = ctx
        self._lease = lease_seconds
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="job-heartbeat", daemon=True)

    def __enter__(self) -> _Heartbeat:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=10)

    def _run(self) -> None:
        while not self._stop.wait(self._lease / 3):
            try:
                with transaction(self._factory) as s:
                    alive = queue.heartbeat(
                        s, self._ctx.job_id, self._ctx.attempt, lease_seconds=self._lease
                    )
            except Exception as exc:  # keep the handler running; the lease may still expire
                logger.warning("job_heartbeat_error", extra={"exc_type": type(exc).__name__})
                continue
            if not alive:
                self._ctx.lease_lost.set()
                return


def _fail(
    factory: sessionmaker[Session],
    claimed: queue.ClaimedJob,
    *,
    code: str,
    retryable: bool,
    now: datetime | None,
) -> JobState | None:
    with transaction(factory) as s:
        return queue.record_failure(
            s, claimed.id, claimed.attempt, error_code=code, retryable=retryable, now=now
        )


def run_job(
    factory: sessionmaker[Session],
    registry: JobRegistry,
    settings: Settings,
    claimed: queue.ClaimedJob,
    *,
    now: datetime | None = None,
    heartbeat: bool = True,
) -> JobState | None:
    """Run one claimed job; returns its new state (``None`` if the lease was lost)."""
    log = {"job_id": str(claimed.id), "job_type": claimed.job_type, "attempt": claimed.attempt}
    handler = registry.get(claimed.job_type)
    if handler is None:
        logger.error("job_unknown_type", extra=log)
        return _fail(factory, claimed, code="unknown_job_type", retryable=False, now=now)
    ctx = JobContext(
        job_id=claimed.id,
        job_type=claimed.job_type,
        workspace_id=claimed.workspace_id,
        resource_id=claimed.resource_id,
        attempt=claimed.attempt,
        settings=settings,
    )
    lease = settings.worker_lease_seconds
    try:
        beat = _Heartbeat(factory, ctx, lease) if heartbeat else _NoHeartbeat()
        with beat, transaction(factory) as session:
            handler(session, ctx)
            if not queue.complete(session, claimed.id, claimed.attempt, now=now):
                raise LeaseLostError
    except LeaseLostError:
        logger.warning("job_lease_lost", extra=log)
        return None
    except JobError as exc:
        logger.warning("job_failed", extra={**log, "error_code": queue.safe_code(exc.code)})
        return _fail(factory, claimed, code=exc.code, retryable=exc.retryable, now=now)
    except Exception as exc:
        # Exception text may contain private data: log the type only.
        logger.error("job_crashed", extra={**log, "exc_type": type(exc).__name__})
        return _fail(factory, claimed, code="handler_error", retryable=True, now=now)
    logger.info("job_succeeded", extra=log)
    return JobState.SUCCEEDED


class _NoHeartbeat:
    def __enter__(self) -> _NoHeartbeat:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None


def claim_next(
    factory: sessionmaker[Session],
    settings: Settings,
    registry: JobRegistry,
    *,
    now: datetime | None = None,
) -> queue.ClaimedJob | None:
    """Claim one job in its own short transaction (committed so the lease is visible)."""
    with transaction(factory) as s:
        return queue.claim(
            s, lease_seconds=settings.worker_lease_seconds, now=now, job_types=registry.job_types
        )


def run_once(
    factory: sessionmaker[Session],
    settings: Settings,
    registry: JobRegistry,
    *,
    max_jobs: int = 10,
    now: datetime | None = None,
    heartbeat: bool = True,
) -> int:
    """Claim and run up to ``max_jobs`` due jobs; returns how many were run."""
    processed = 0
    while processed < max_jobs:
        claimed = claim_next(factory, settings, registry, now=now)
        if claimed is None:
            break
        run_job(factory, registry, settings, claimed, now=now, heartbeat=heartbeat)
        processed += 1
    return processed
