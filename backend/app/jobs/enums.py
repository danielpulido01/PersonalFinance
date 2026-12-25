"""Job queue states (``ops.job.state``)."""

from __future__ import annotations

from enum import StrEnum


class JobState(StrEnum):
    """``queued -> running -> succeeded | failed``; a retryable failure goes back to ``queued``
    with a later ``next_run_at``; ``failed`` is terminal (retry limit reached or permanent)."""

    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL_JOB_STATES: frozenset[JobState] = frozenset(
    {JobState.SUCCEEDED, JobState.FAILED, JobState.CANCELLED}
)
