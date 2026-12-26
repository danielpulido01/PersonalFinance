"""Job handler registry, handler context and the error types handlers raise."""

from __future__ import annotations

import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from app.core.config import Settings


@dataclass(frozen=True)
class JobContext:
    """What a handler gets besides its session. ``lease_lost`` is set if a heartbeat fails."""

    job_id: uuid.UUID
    job_type: str
    workspace_id: uuid.UUID | None
    resource_id: str | None
    attempt: int
    settings: Settings
    lease_lost: threading.Event = field(default_factory=threading.Event)


#: A handler does its work in the given session (the runner commits it together with the job's
#: completion). It must be idempotent: jobs are delivered at least once.
Handler = Callable[[Session, JobContext], None]


class JobError(Exception):
    """Base class; ``code`` is a short slug stored on the job row (never data)."""

    retryable = True

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class RetryableJobError(JobError):
    retryable = True


class PermanentJobError(JobError):
    retryable = False


class JobRegistry:
    def __init__(self) -> None:
        self._handlers: dict[str, Handler] = {}

    def register(self, job_type: str) -> Callable[[Handler], Handler]:
        def decorator(fn: Handler) -> Handler:
            self.add(job_type, fn)
            return fn

        return decorator

    def add(self, job_type: str, fn: Handler) -> None:
        if job_type in self._handlers:
            raise ValueError(f"duplicate handler for {job_type}")
        self._handlers[job_type] = fn

    def get(self, job_type: str) -> Handler | None:
        return self._handlers.get(job_type)

    @property
    def job_types(self) -> frozenset[str]:
        return frozenset(self._handlers)


def default_registry() -> JobRegistry:
    """Every handler the worker runs. Feature modules register here (one line each)."""
    from app.backup.retention import RETENTION_JOB_TYPE, retention_job
    from app.backup.service import BACKUP_JOB_TYPE, backup_job
    from app.ingestion.ibkr_sync import SYNC_JOB_TYPE, ibkr_sync_job
    from app.ingestion.staging import PARSE_JOB_TYPE, parse_import_job

    registry = JobRegistry()
    registry.add(PARSE_JOB_TYPE, parse_import_job)
    registry.add(BACKUP_JOB_TYPE, backup_job)
    registry.add(RETENTION_JOB_TYPE, retention_job)
    registry.add(SYNC_JOB_TYPE, ibkr_sync_job)
    return registry
