"""ops.job queue: SKIP LOCKED claims, leases, fencing, retry/backoff and dead-lettering.

Every test uses its own random job type so jobs of other tests in the shared database are never
claimed. Times are passed explicitly to simulate lease expiry without sleeping.
"""

from __future__ import annotations

import threading
import uuid
from datetime import UTC, datetime, timedelta, tzinfo

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.db import transaction
from app.core.models import AuditEvent, Workspace
from app.ingestion.examples import USD_CARD
from app.ingestion.models import StagedRow
from app.ingestion.staging import parse_import_job
from app.jobs import queue, runner
from app.jobs.enums import JobState
from app.jobs.models import Job
from app.jobs.registry import JobContext, JobRegistry, PermanentJobError, RetryableJobError
from tests.support.api import api_client
from tests.support.imports import (
    card_csv,
    card_rows,
    make_account,
    make_profile,
    upload,
)

pytestmark = pytest.mark.integration
LEASE = 30.0


@pytest.fixture
def job_type() -> str:
    return f"test.{uuid.uuid4().hex[:12]}"


@pytest.fixture
def settings_db(settings_db: Settings) -> Settings:
    return settings_db.model_copy(update={"worker_lease_seconds": LEASE})


def _enqueue(
    factory: sessionmaker[Session], job_type: str, *, max_attempts: int = 3, key: str | None = None
) -> uuid.UUID:
    with transaction(factory) as s:
        job, _ = queue.enqueue(
            s,
            job_type=job_type,
            idempotency_key=key or f"{job_type}:{uuid.uuid4()}",
            max_attempts=max_attempts,
            run_at=datetime.now(UTC) - timedelta(seconds=1),
        )
        return job.id


def _claim(
    factory: sessionmaker[Session], job_type: str, now: datetime | None = None
) -> queue.ClaimedJob | None:
    with transaction(factory) as s:
        return queue.claim(
            s,
            lease_seconds=LEASE,
            now=now,
            job_types=frozenset({job_type}),
        )


def _job(factory: sessionmaker[Session], job_id: uuid.UUID) -> Job:
    with transaction(factory) as s:
        job = s.get(Job, job_id)
        assert job is not None
        return job


def test_enqueue_is_idempotent_by_key(
    session_factory: sessionmaker[Session], job_type: str
) -> None:
    key = f"{job_type}:resource-1"
    first = _enqueue(session_factory, job_type, key=key)
    second = _enqueue(session_factory, job_type, key=key)
    assert first == second
    with transaction(session_factory) as s:
        assert s.scalar(select(func.count()).select_from(Job).where(Job.job_type == job_type)) == 1
    with (
        pytest.raises(ValueError, match="invalid_idempotency_key"),
        transaction(session_factory) as s,
    ):
        queue.enqueue(s, job_type=job_type, idempotency_key="has spaces and secrets?")


def test_skip_locked_claims_are_exclusive(
    session_factory: sessionmaker[Session], job_type: str
) -> None:
    ids = {_enqueue(session_factory, job_type) for _ in range(5)}
    claimed: list[uuid.UUID] = []
    lock = threading.Lock()
    barrier = threading.Barrier(8)

    def worker() -> None:
        barrier.wait(timeout=10)
        while (job := _claim(session_factory, job_type)) is not None:
            with lock:
                claimed.append(job.id)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert sorted(claimed) == sorted(ids)  # every job claimed exactly once


def test_open_transaction_lock_is_skipped(
    session_factory: sessionmaker[Session], job_type: str
) -> None:
    job_id = _enqueue(session_factory, job_type)
    with session_factory() as holder, holder.begin():
        locked = queue.claim(holder, lease_seconds=LEASE, job_types=frozenset({job_type}))
        assert locked is not None and locked.id == job_id
        # While the first claim is uncommitted the row is locked: others skip it.
        assert _claim(session_factory, job_type) is None


def test_lease_expiry_reclaim_and_fencing(
    session_factory: sessionmaker[Session], job_type: str
) -> None:
    job_id = _enqueue(session_factory, job_type)
    t0 = datetime.now(UTC)
    first = _claim(session_factory, job_type, t0)
    assert first is not None and first.attempt == 1
    # Within the lease nobody else can take it.
    assert _claim(session_factory, job_type, t0 + timedelta(seconds=LEASE - 1)) is None
    # Heartbeat extends the lease.
    with transaction(session_factory) as s:
        assert queue.heartbeat(
            s, job_id, 1, lease_seconds=LEASE, now=t0 + timedelta(seconds=LEASE - 1)
        )
    assert _claim(session_factory, job_type, t0 + timedelta(seconds=LEASE + 1)) is None
    # The worker stalls; its lease expires and a second worker reclaims the job.
    later = t0 + timedelta(seconds=3 * LEASE)
    second = _claim(session_factory, job_type, later)
    assert second is not None and second.id == job_id and second.attempt == 2
    with transaction(session_factory) as s:
        assert not queue.heartbeat(s, job_id, 1, lease_seconds=LEASE)  # old lease is lost
        assert not queue.complete(s, job_id, 1)  # the stale worker is fenced out
        assert queue.complete(s, job_id, 2)
    with transaction(session_factory) as s:
        assert not queue.complete(s, job_id, 2)  # completes once only
        assert queue.record_failure(s, job_id, 1, error_code="x", retryable=True) is None
    job = _job(session_factory, job_id)
    assert job.state == JobState.SUCCEEDED and job.attempts == 2 and job.finished_at


def test_retry_with_backoff_then_dead_letter(
    session_factory: sessionmaker[Session], settings_db: Settings, job_type: str
) -> None:
    calls: list[int] = []
    registry = JobRegistry()

    @registry.register(job_type)
    def flaky(_session: Session, ctx: JobContext) -> None:
        calls.append(ctx.attempt)
        raise RetryableJobError("provider_unavailable")

    job_id = _enqueue(session_factory, job_type, max_attempts=3)
    now = datetime.now(UTC)
    for attempt in (1, 2, 3):
        claimed = _claim(session_factory, job_type, now)
        assert claimed is not None and claimed.attempt == attempt
        state = runner.run_job(
            session_factory, registry, settings_db, claimed, now=now, heartbeat=False
        )
        job = _job(session_factory, job_id)
        if attempt < 3:
            assert state == JobState.QUEUED
            delay = queue.backoff_seconds(attempt)
            assert job.next_run_at == now + timedelta(seconds=delay)
            # Not due before the backoff elapses.
            assert _claim(session_factory, job_type, now + timedelta(seconds=delay / 2)) is None
            now = now + timedelta(seconds=delay)
        else:
            assert state == JobState.DEAD_LETTER
    assert calls == [1, 2, 3]
    job = _job(session_factory, job_id)
    assert job.state == JobState.DEAD_LETTER
    assert job.error_code == "provider_unavailable" and job.finished_at is not None
    assert _claim(session_factory, job_type, now + timedelta(days=1)) is None


def test_permanent_failure_and_crash_codes(
    session_factory: sessionmaker[Session], settings_db: Settings, job_type: str
) -> None:
    registry = JobRegistry()

    @registry.register(job_type)
    def boom(_session: Session, ctx: JobContext) -> None:
        if ctx.attempt == 1:
            raise RuntimeError("private detail that must not be stored")
        raise PermanentJobError("bad_input")

    job_id = _enqueue(session_factory, job_type)
    now = datetime.now(UTC)
    claimed = _claim(session_factory, job_type, now)
    assert claimed is not None
    assert (
        runner.run_job(session_factory, registry, settings_db, claimed, now=now, heartbeat=False)
        == JobState.QUEUED
    )
    assert _job(session_factory, job_id).error_code == "handler_error"
    later = now + timedelta(hours=1)
    claimed = _claim(session_factory, job_type, later)
    assert claimed is not None
    assert (
        runner.run_job(session_factory, registry, settings_db, claimed, now=later, heartbeat=False)
        == JobState.FAILED
    )
    job = _job(session_factory, job_id)
    assert job.state == JobState.FAILED and job.error_code == "bad_input"


def test_expired_last_attempt_is_dead_lettered(
    session_factory: sessionmaker[Session], job_type: str
) -> None:
    job_id = _enqueue(session_factory, job_type, max_attempts=1)
    t0 = datetime.now(UTC)
    assert _claim(session_factory, job_type, t0) is not None
    assert _claim(session_factory, job_type, t0 + timedelta(seconds=2 * LEASE)) is None
    job = _job(session_factory, job_id)
    assert job.state == JobState.DEAD_LETTER and job.error_code == "lease_expired"


def test_two_workers_cannot_complete_the_same_job_twice(
    session_factory: sessionmaker[Session],
    settings_db: Settings,
    new_workspace: Workspace,
    job_type: str,
) -> None:
    """A stalled worker whose lease was taken over has its handler writes rolled back."""
    registry = JobRegistry()

    @registry.register(job_type)
    def write_audit(session: Session, ctx: JobContext) -> None:
        session.add(
            AuditEvent(
                workspace_id=new_workspace.id,
                action="test.job_effect",
                entity_type="job",
                entity_id=ctx.job_id,
                actor="worker",
                reason_code=f"attempt_{ctx.attempt}",
            )
        )

    job_id = _enqueue(session_factory, job_type)
    t0 = datetime.now(UTC)
    stale = _claim(session_factory, job_type, t0)
    later = t0 + timedelta(seconds=2 * LEASE)
    fresh = _claim(session_factory, job_type, later)
    assert stale is not None and fresh is not None
    assert (
        runner.run_job(session_factory, registry, settings_db, fresh, now=later, heartbeat=False)
        == JobState.SUCCEEDED
    )
    assert (
        runner.run_job(session_factory, registry, settings_db, stale, now=later, heartbeat=False)
        is None
    )
    with transaction(session_factory) as s:
        effects = s.scalars(
            select(AuditEvent.reason_code).where(
                AuditEvent.entity_id == job_id, AuditEvent.action == "test.job_effect"
            )
        ).all()
    assert list(effects) == ["attempt_2"]


def test_parse_job_lease_expiry_retry_runs_once(
    postgres_url: str,
    session_factory: sessionmaker[Session],
    settings_db: Settings,
    new_workspace: Workspace,
    job_type: str,
) -> None:
    """The real parse handler: a crashed first attempt is retried; staging happens once."""
    ws = new_workspace.id
    account = make_account(session_factory, ws)
    profile = make_profile(session_factory, ws, USD_CARD)
    with api_client(settings_db, ws) as api:
        code, body = upload(api, card_csv(card_rows(1, 2)), account_id=account, profile_id=profile)
    assert code == 201
    registry = JobRegistry()
    registry.add(job_type, parse_import_job)
    with transaction(session_factory) as s:
        job, _ = queue.enqueue(
            s,
            job_type=job_type,
            idempotency_key=f"{job_type}:{body['id']}",
            resource_id=str(body["id"]),
            workspace_id=ws,
            run_at=datetime.now(UTC) - timedelta(seconds=1),
        )
        job_id = job.id
    t0 = datetime.now(UTC)
    crashed = _claim(session_factory, job_type, t0)  # worker dies without finishing
    assert crashed is not None
    later = t0 + timedelta(seconds=2 * LEASE)
    retry = _claim(session_factory, job_type, later)
    assert retry is not None and retry.attempt == 2
    assert (
        runner.run_job(session_factory, registry, settings_db, retry, now=later, heartbeat=False)
        == JobState.SUCCEEDED
    )
    # The original worker wakes up and tries to finish: fenced out, nothing staged twice.
    assert (
        runner.run_job(session_factory, registry, settings_db, crashed, now=later, heartbeat=False)
        is None
    )
    with transaction(session_factory) as s:
        rows = s.scalar(
            select(func.count()).select_from(StagedRow).where(StagedRow.workspace_id == ws)
        )
    assert rows == 2
    assert _job(session_factory, job_id).state == JobState.SUCCEEDED


def test_heartbeat_thread_keeps_lease_alive(
    session_factory: sessionmaker[Session], settings_db: Settings, job_type: str
) -> None:
    short = settings_db.model_copy(update={"worker_lease_seconds": 0.6})
    registry = JobRegistry()
    seen: list[bool] = []

    @registry.register(job_type)
    def slow(_session: Session, ctx: JobContext) -> None:
        ctx.lease_lost.wait(1.5)  # longer than the lease; heartbeats renew it meanwhile
        seen.append(ctx.lease_lost.is_set())

    job_id = _enqueue(session_factory, job_type)
    with transaction(session_factory) as s:
        claimed = queue.claim(s, lease_seconds=0.6, job_types=frozenset({job_type}))
    assert claimed is not None
    assert runner.run_job(session_factory, registry, short, claimed) == JobState.SUCCEEDED
    assert seen == [False]
    assert _job(session_factory, job_id).heartbeat_at is not None


# --- one clock: the application's clock must not matter (it can differ from the database's) ---


def _shift_app_clock(monkeypatch: pytest.MonkeyPatch, offset: timedelta) -> None:
    class ShiftedDatetime(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> ShiftedDatetime:  # type: ignore[override]
            return super().now(tz) + offset

    monkeypatch.setattr(queue, "datetime", ShiftedDatetime)


def _db_now(factory: sessionmaker[Session]) -> datetime:
    with transaction(factory) as s:
        now = s.scalar(select(func.clock_timestamp()))
        assert isinstance(now, datetime)
        return now


def test_new_job_is_due_when_the_app_clock_is_behind(
    session_factory: sessionmaker[Session], job_type: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _shift_app_clock(monkeypatch, timedelta(hours=-1))
    with transaction(session_factory) as s:
        job, _ = queue.enqueue(s, job_type=job_type, idempotency_key=f"{job_type}:1")
    claimed = _claim(session_factory, job_type)
    assert claimed is not None and claimed.id == job.id


def _step_db_clock_back(monkeypatch: pytest.MonkeyPatch, step: timedelta) -> None:
    """The queue reads a database clock that was set back by ``step`` after the last enqueue."""
    db_now = queue.db_now
    monkeypatch.setattr(queue, "db_now", lambda session: db_now(session) - step)


def test_new_job_is_due_after_the_database_clock_steps_back(
    session_factory: sessionmaker[Session], job_type: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    with transaction(session_factory) as s:
        job, _ = queue.enqueue(s, job_type=job_type, idempotency_key=f"{job_type}:1")
    _step_db_clock_back(monkeypatch, timedelta(seconds=5))
    claimed = _claim(session_factory, job_type)
    assert claimed is not None and claimed.id == job.id


def test_a_scheduled_job_and_a_retry_still_wait(
    session_factory: sessionmaker[Session], job_type: str
) -> None:
    with transaction(session_factory) as s:
        now = queue.db_now(s)
        run_at = now + timedelta(minutes=5)
        queue.enqueue(s, job_type=job_type, idempotency_key=f"{job_type}:1", run_at=run_at)
    assert _claim(session_factory, job_type, now=now) is None
    claimed = _claim(session_factory, job_type, now=run_at)
    assert claimed is not None
    with transaction(session_factory) as s:
        queue.record_failure(s, claimed.id, 1, error_code="synthetic", retryable=True, now=run_at)
    assert _claim(session_factory, job_type, now=run_at) is None


@pytest.mark.parametrize("offset", [timedelta(hours=-1), timedelta(hours=1)])
def test_lease_and_backoff_use_the_database_clock(
    session_factory: sessionmaker[Session],
    job_type: str,
    monkeypatch: pytest.MonkeyPatch,
    offset: timedelta,
) -> None:
    lease = timedelta(seconds=LEASE)
    job_id = _enqueue(session_factory, job_type)
    _shift_app_clock(monkeypatch, offset)

    before = _db_now(session_factory)
    claimed = _claim(session_factory, job_type, now=before)  # due whatever the default clock is
    assert claimed is not None
    # A live lease is not taken over, and renewing it counts from the database's time.
    assert _claim(session_factory, job_type) is None
    with transaction(session_factory) as s:
        assert queue.heartbeat(s, job_id, 1, lease_seconds=LEASE)
    after = _db_now(session_factory)
    renewed = _job(session_factory, job_id)
    assert renewed.lease_until is not None and renewed.heartbeat_at is not None
    assert before + lease <= renewed.lease_until <= after + lease
    assert before <= renewed.heartbeat_at <= after

    before = _db_now(session_factory)
    with transaction(session_factory) as s:
        state = queue.record_failure(s, job_id, 1, error_code="synthetic", retryable=True)
    assert state == JobState.QUEUED
    backoff = timedelta(seconds=queue.backoff_seconds(1))
    retry_at = _job(session_factory, job_id).next_run_at
    assert before + backoff <= retry_at <= _db_now(session_factory) + backoff


def test_finish_time_is_when_the_job_finished_not_when_its_transaction_began(
    session_factory: sessionmaker[Session], job_type: str
) -> None:
    job_id = _enqueue(session_factory, job_type)
    assert _claim(session_factory, job_type) is not None
    with transaction(session_factory) as s:
        started = s.scalar(select(func.now()))
        s.execute(select(func.pg_sleep(0.05)))
        assert queue.complete(s, job_id, 1)
    finished = _job(session_factory, job_id).finished_at
    assert started is not None and finished is not None
    assert finished >= started + timedelta(seconds=0.05)
