"""Postgres-backed job queue on ``ops.job`` (blueprint section 2).

* **Enqueue** is idempotent: ``idempotency_key`` is UNIQUE, so enqueueing the same logical work
  twice returns the existing job (``INSERT ... ON CONFLICT DO NOTHING``).
* **Exclusive enqueue** (:func:`enqueue_exclusive`) keeps at most one active job of a type per
  workspace: it takes an advisory lock before it looks for an active job.
* **Claim** uses ``SELECT ... FOR UPDATE SKIP LOCKED``: concurrent workers never claim the same
  row. A claim sets ``state=running``, increments ``attempts`` and grants a lease
  (``lease_until``). A ``running`` job whose lease expired (crashed/stalled worker) is
  reclaimable; if it has no attempts left it is dead-lettered instead.
* **Fencing**: ``attempts`` is the lease token. :func:`complete` and :func:`record_failure` only
  apply when the job is still ``running`` with the attempt number the caller claimed, so a worker
  whose lease was taken over can never finish the job (its handler transaction is rolled back).
* **Retry**: retryable failures go back to ``queued`` with exponential backoff until
  ``max_attempts``; then ``dead_letter``. Permanent failures go straight to ``failed``.

Jobs are at-least-once; handlers must be idempotent. Rows hold ids and codes only: never
secrets, raw file content, descriptions or amounts.

Every function runs inside the caller's transaction and never commits. All times come from the
database clock (:func:`db_now`), like the default ``next_run_at`` of a new job: an application
host whose clock differs must not see a new job as "not due yet" or a live lease as expired.
The database clock can be set back too (a virtual machine syncing with its host), so a job that
was due when it was queued is claimed without comparing its time with the clock.
Tests pass ``now`` explicitly to simulate lease expiry without sleeping.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.core.db import advisory_xact_lock
from app.core.http import exponential_backoff
from app.jobs.enums import ACTIVE_JOB_STATES, JobState
from app.jobs.models import Job

DEFAULT_MAX_ATTEMPTS = 5
BACKOFF_BASE_SECONDS = 2.0
BACKOFF_CAP_SECONDS = 15 * 60.0
_CODE = re.compile(r"^[a-z0-9_.]{1,64}$")
_KEY = re.compile(r"^[A-Za-z0-9_.:\-]{1,200}$")


def db_now(session: Session) -> datetime:
    """The database's current time. Not ``now()``, which is when the transaction began: a job
    finishes in the same transaction as its handler, which may have run for minutes."""
    now: datetime = session.execute(select(func.clock_timestamp())).scalar_one()
    return now


def backoff_seconds(
    attempt: int, *, base: float = BACKOFF_BASE_SECONDS, cap: float = BACKOFF_CAP_SECONDS
) -> float:
    """Delay before retry number ``attempt`` (1-based): ``base * 2**(attempt-1)``, capped."""
    return exponential_backoff(attempt, base=base, cap=cap)


def safe_code(code: str) -> str:
    """Error codes stored on jobs are short slugs (never messages that might carry data)."""
    return code if _CODE.fullmatch(code) else "handler_error"


@dataclass(frozen=True)
class ClaimedJob:
    id: uuid.UUID
    job_type: str
    workspace_id: uuid.UUID | None
    resource_id: str | None
    attempt: int
    max_attempts: int
    lease_until: datetime


def enqueue(
    session: Session,
    *,
    job_type: str,
    idempotency_key: str,
    resource_id: str | None = None,
    workspace_id: uuid.UUID | None = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    run_at: datetime | None = None,
) -> tuple[Job, bool]:
    """Insert a queued job, or return the existing job with this key. Returns ``(job, created)``.

    ``idempotency_key`` and ``resource_id`` must be built from ids, never from user content.
    """
    if not _KEY.fullmatch(idempotency_key):
        raise ValueError("invalid_idempotency_key")
    if not _CODE.fullmatch(job_type):
        raise ValueError("invalid_job_type")
    values: dict[str, object] = {
        "job_type": job_type,
        "idempotency_key": idempotency_key,
        "resource_id": resource_id,
        "workspace_id": workspace_id,
        "max_attempts": max_attempts,
    }
    if run_at is not None:
        values["next_run_at"] = run_at
    new_id = session.scalar(
        insert(Job)
        .values(**values)
        .on_conflict_do_nothing(index_elements=["idempotency_key"])
        .returning(Job.id)
    )
    if new_id is not None:
        job = session.get(Job, new_id)
        assert job is not None  # noqa: S101 - just inserted
        return job, True
    existing = job_by_key(session, idempotency_key)
    assert existing is not None  # noqa: S101 - the key conflicted
    return existing, False


def enqueue_exclusive(
    session: Session,
    *,
    job_type: str,
    workspace_id: uuid.UUID,
    resource_id: str | None = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
) -> tuple[Job, bool]:
    """Queue a job unless the workspace has an active one of this type. Returns ``(job, reused)``.

    The lock is held until the caller's transaction ends, so a simultaneous request waits for
    the commit and then sees the job. This only covers jobs queued through this function.
    """
    advisory_xact_lock(session, f"enqueue_exclusive:{job_type}:{workspace_id}")
    active = active_job(session, workspace_id, job_type)
    if active is not None:
        return active, True
    job, _ = enqueue(
        session,
        job_type=job_type,
        idempotency_key=f"{job_type}:{workspace_id}:{uuid.uuid4()}",
        resource_id=resource_id,
        workspace_id=workspace_id,
        max_attempts=max_attempts,
    )
    return job, False


def claim(
    session: Session,
    *,
    lease_seconds: float,
    now: datetime | None = None,
    job_types: frozenset[str] | None = None,
) -> ClaimedJob | None:
    """Claim the next due job (or an expired lease) with SKIP LOCKED; ``None`` if none is due.

    The caller must commit right away so the lease becomes visible to other workers.
    """
    now = now or db_now(session)
    while True:
        stmt = (
            select(Job)
            .where(
                or_(
                    and_(
                        Job.state == JobState.QUEUED,
                        # Due when it was queued: still due if the clock was set back since.
                        or_(Job.next_run_at <= now, Job.next_run_at <= Job.created_at),
                    ),
                    and_(Job.state == JobState.RUNNING, Job.lease_until < now),
                )
            )
            .order_by(Job.next_run_at, Job.created_at, Job.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if job_types is not None:
            stmt = stmt.where(Job.job_type.in_(sorted(job_types)))
        job = session.scalars(stmt).first()
        if job is None:
            return None
        if job.state == JobState.RUNNING and job.attempts >= job.max_attempts:
            # The last allowed attempt died without finishing: dead-letter, then look again.
            job.state = JobState.DEAD_LETTER
            job.error_code = "lease_expired"
            job.lease_until = None
            job.finished_at = now
            session.flush()
            continue
        job.state = JobState.RUNNING
        job.attempts += 1
        job.lease_until = now + timedelta(seconds=lease_seconds)
        job.heartbeat_at = now
        session.flush()
        return ClaimedJob(
            id=job.id,
            job_type=job.job_type,
            workspace_id=job.workspace_id,
            resource_id=job.resource_id,
            attempt=job.attempts,
            max_attempts=job.max_attempts,
            lease_until=job.lease_until,
        )


def _fenced(job_id: uuid.UUID, attempt: int) -> tuple[object, ...]:
    return (Job.id == job_id, Job.state == JobState.RUNNING, Job.attempts == attempt)


def heartbeat(
    session: Session,
    job_id: uuid.UUID,
    attempt: int,
    *,
    lease_seconds: float,
    now: datetime | None = None,
) -> bool:
    """Renew the lease of the attempt we hold. ``False`` means the lease was lost."""
    now = now or db_now(session)
    renewed = session.scalar(
        update(Job)
        .where(*_fenced(job_id, attempt))  # type: ignore[arg-type]
        .values(heartbeat_at=now, lease_until=now + timedelta(seconds=lease_seconds))
        .returning(Job.id)
    )
    return renewed is not None


def complete(
    session: Session, job_id: uuid.UUID, attempt: int, *, now: datetime | None = None
) -> bool:
    """Mark the claimed attempt succeeded. ``False`` when fenced out (another attempt owns it).

    Call it in the same transaction as the handler's writes so both commit (or neither does).
    """
    now = now or db_now(session)
    done = session.scalar(
        update(Job)
        .where(*_fenced(job_id, attempt))  # type: ignore[arg-type]
        .values(state=JobState.SUCCEEDED, finished_at=now, lease_until=None, error_code=None)
        .returning(Job.id)
    )
    return done is not None


def record_failure(
    session: Session,
    job_id: uuid.UUID,
    attempt: int,
    *,
    error_code: str,
    retryable: bool,
    now: datetime | None = None,
) -> JobState | None:
    """Requeue with backoff, dead-letter (retries exhausted) or fail (permanent).

    Returns the new state, or ``None`` when fenced out.
    """
    now = now or db_now(session)
    job = session.scalars(
        select(Job).where(*_fenced(job_id, attempt)).with_for_update()  # type: ignore[arg-type]
    ).first()
    if job is None:
        return None
    job.error_code = safe_code(error_code)
    job.lease_until = None
    if retryable and job.attempts < job.max_attempts:
        job.state = JobState.QUEUED
        job.next_run_at = now + timedelta(seconds=backoff_seconds(job.attempts))
    else:
        job.state = JobState.DEAD_LETTER if retryable else JobState.FAILED
        job.finished_at = now
    session.flush()
    return job.state


def get_job(
    session: Session, job_id: uuid.UUID, *, workspace_id: uuid.UUID, job_type: str | None = None
) -> Job | None:
    stmt = select(Job).where(Job.id == job_id, Job.workspace_id == workspace_id)
    if job_type is not None:
        stmt = stmt.where(Job.job_type == job_type)
    return session.scalars(stmt).first()


def job_by_key(session: Session, idempotency_key: str) -> Job | None:
    return session.scalars(select(Job).where(Job.idempotency_key == idempotency_key)).first()


def jobs_by_key(session: Session, idempotency_keys: Sequence[str]) -> dict[str, Job]:
    """The jobs with these keys, by key, in one query. Keys without a job are left out."""
    if not idempotency_keys:
        return {}
    jobs = session.scalars(select(Job).where(Job.idempotency_key.in_(idempotency_keys)))
    return {job.idempotency_key: job for job in jobs}


def active_job(session: Session, workspace_id: uuid.UUID, job_type: str) -> Job | None:
    """The workspace's newest queued or running job of this type."""
    return session.scalars(
        select(Job)
        .where(
            Job.workspace_id == workspace_id,
            Job.job_type == job_type,
            Job.state.in_(ACTIVE_JOB_STATES),
        )
        .order_by(Job.created_at.desc(), Job.id.desc())
        .limit(1)
    ).first()


def latest_job(
    session: Session, workspace_id: uuid.UUID, job_type: str, *, succeeded: bool = False
) -> Job | None:
    """The workspace's last created job of this type, or the last one to finish successfully."""
    stmt = select(Job).where(Job.workspace_id == workspace_id, Job.job_type == job_type)
    if succeeded:
        stmt = stmt.where(Job.state == JobState.SUCCEEDED).order_by(
            Job.finished_at.desc().nulls_last()
        )
    else:
        stmt = stmt.order_by(Job.created_at.desc(), Job.id.desc())
    return session.scalars(stmt.limit(1)).first()
