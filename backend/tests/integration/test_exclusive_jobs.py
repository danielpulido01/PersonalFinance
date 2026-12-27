"""One active backup / IBKR sync per workspace, also for simultaneous requests (synthetic data).

The race is made deterministic instead of repeated: the first request is held just before it
commits its job, and is released once the second request has either finished (it did not wait,
so it could not see the first job) or is waiting for the advisory lock.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response
from pydantic import SecretStr
from sqlalchemy import Engine, event, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.backup.service import BACKUP_JOB_TYPE
from app.core.config import Settings
from app.core.db import advisory_xact_lock, transaction
from app.core.storage import write_key_file
from app.ingestion.ibkr_sync import SYNC_JOB_TYPE
from app.jobs import queue
from app.jobs.enums import JobState
from app.jobs.models import Job
from app.main import create_app
from tests.support.api import client_for, login_as

pytestmark = pytest.mark.integration
V1 = "/api/v1"
WAIT_SECONDS = 20.0


@pytest.fixture
def settings_db(settings_db: Settings, tmp_path: Path) -> Settings:
    key_file = tmp_path / "keys" / "backup.key"
    write_key_file(key_file)
    return settings_db.model_copy(
        update={
            "ibkr_flex_token": SecretStr("synthetic-flex-token"),
            "ibkr_flex_query_id": SecretStr("000000"),
            "backup_dir": tmp_path / "backups",
            "backup_key_file": key_file,
        }
    )


@pytest.fixture(autouse=True)
def _retire_jobs(session_factory: sessionmaker[Session], ws: uuid.UUID) -> Iterator[None]:
    """Leave nothing queued for other tests' workers in the shared database."""
    yield
    with transaction(session_factory) as s:
        for job in s.scalars(select(Job).where(Job.workspace_id == ws)):
            job.state = JobState.CANCELLED


def _waiting_for_advisory_lock(engine: Engine, holder_pid: int) -> bool:
    with engine.connect() as conn:
        waiting = conn.scalar(
            text(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE wait_event_type = 'Lock' AND wait_event = 'advisory' "
                "AND :pid = ANY(pg_blocking_pids(pid))"
            ),
            {"pid": holder_pid},
        )
    return bool(waiting)


def _post_simultaneously(
    settings: Settings,
    ws: uuid.UUID,
    engine: Engine,
    post: Callable[[TestClient], Response],
) -> tuple[Response, Response]:
    """Send ``post`` twice so that the second runs while the first has not committed its job."""
    app = create_app(settings)
    login_as(app, ws)
    first_holds = threading.Event()
    second_done = threading.Event()
    waited: list[bool] = []

    def hold_first(session: Session) -> None:
        if first_holds.is_set() or not any(
            isinstance(o, Job) for o in session.identity_map.values()
        ):
            return
        pid = session.scalar(select(text("pg_backend_pid()")))
        assert isinstance(pid, int)
        first_holds.set()
        deadline = time.monotonic() + WAIT_SECONDS
        while time.monotonic() < deadline and not second_done.is_set():
            if _waiting_for_advisory_lock(engine, pid):
                waited.append(True)
                return
            time.sleep(0.02)

    def second() -> Response:
        try:
            return post(client_for(app))
        finally:
            second_done.set()

    with client_for(app), ThreadPoolExecutor(max_workers=2) as pool:
        event.listen(app.state.session_factory, "before_commit", hold_first)
        one = pool.submit(post, client_for(app))
        assert first_holds.wait(WAIT_SECONDS), "the first request never reached its commit"
        two = pool.submit(second)
        responses = one.result(WAIT_SECONDS * 2), two.result(WAIT_SECONDS * 2)
    assert waited or second_done.is_set()
    return responses


def _jobs(factory: sessionmaker[Session], ws: uuid.UUID, job_type: str) -> list[Job]:
    with transaction(factory) as s:
        return list(s.scalars(select(Job).where(Job.workspace_id == ws, Job.job_type == job_type)))


def test_simultaneous_backup_requests_queue_one_job(
    settings_db: Settings,
    ws: uuid.UUID,
    db_engine: Engine,
    session_factory: sessionmaker[Session],
) -> None:
    first, second = _post_simultaneously(
        settings_db, ws, db_engine, lambda c: c.post(f"{V1}/settings/backup")
    )
    assert (first.status_code, second.status_code) == (202, 202), second.text
    (job,) = _jobs(session_factory, ws, BACKUP_JOB_TYPE)
    assert first.json()["id"] == second.json()["id"] == str(job.id)
    assert job.max_attempts == 1


def test_simultaneous_ibkr_sync_requests_queue_one_job(
    settings_db: Settings,
    ws: uuid.UUID,
    db_engine: Engine,
    session_factory: sessionmaker[Session],
) -> None:
    period = {"from_date": "2026-04-01", "to_date": "2026-04-30"}
    first, second = _post_simultaneously(
        settings_db, ws, db_engine, lambda c: c.post(f"{V1}/sync/ibkr", json=period)
    )
    assert (first.status_code, second.status_code) == (202, 200), second.text
    assert (first.json()["reused"], second.json()["reused"]) == (False, True)
    (job,) = _jobs(session_factory, ws, SYNC_JOB_TYPE)
    assert first.json()["job"]["id"] == second.json()["job"]["id"] == str(job.id)
    assert job.max_attempts == 3


def test_exclusive_enqueue_is_per_type_and_workspace_and_only_while_active(
    session_factory: sessionmaker[Session], ws: uuid.UUID
) -> None:
    job_type = f"test.{uuid.uuid4().hex[:12]}"
    with transaction(session_factory) as s:
        first, reused = queue.enqueue_exclusive(s, job_type=job_type, workspace_id=ws)
        assert not reused
        _, other_type_reused = queue.enqueue_exclusive(s, job_type=f"{job_type}.b", workspace_id=ws)
        assert not other_type_reused
        assert queue.active_job(s, uuid.uuid4(), job_type) is None

    with transaction(session_factory) as s:
        s.get_one(Job, first.id).state = JobState.RUNNING
    with transaction(session_factory) as s:
        again, reused = queue.enqueue_exclusive(s, job_type=job_type, workspace_id=ws)
        assert reused and again.id == first.id
        assert queue.latest_job(s, ws, job_type, succeeded=True) is None

    with transaction(session_factory) as s:
        done = s.get_one(Job, first.id)
        done.state, done.finished_at = JobState.SUCCEEDED, datetime.now(UTC)
    with transaction(session_factory) as s:
        fresh, reused = queue.enqueue_exclusive(s, job_type=job_type, workspace_id=ws)
        assert not reused and fresh.id != first.id
    with transaction(session_factory) as s:
        latest = queue.latest_job(s, ws, job_type)
        succeeded = queue.latest_job(s, ws, job_type, succeeded=True)
        assert latest is not None and latest.id == fresh.id
        assert succeeded is not None and succeeded.id == first.id


def test_advisory_lock_excludes_the_same_key_until_commit(
    session_factory: sessionmaker[Session],
) -> None:
    key = f"test:{uuid.uuid4()}"
    # The same SQL as before the helper existed: old and new code must exclude each other.
    try_lock = text("SELECT pg_try_advisory_xact_lock(hashtextextended(:k, 0))")
    with transaction(session_factory) as holder:
        advisory_xact_lock(holder, key)
        with transaction(session_factory) as other:
            assert other.scalar(try_lock, {"k": key}) is False
            assert other.scalar(try_lock, {"k": f"{key}x"}) is True
    with transaction(session_factory) as other:
        assert other.scalar(try_lock, {"k": key}) is True
