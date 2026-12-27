"""Job queue states (``ops.job.state``)."""

from __future__ import annotations

from enum import StrEnum


class JobState(StrEnum):
    """``queued -> running -> succeeded | failed | dead_letter``.

    A retryable failure goes back to ``queued`` with a later ``next_run_at`` (exponential
    backoff). ``failed`` is terminal for permanent (non-retryable) errors; ``dead_letter`` is
    terminal when the retry limit is exhausted (including repeated lease expiry). A ``running``
    job whose lease expired is reclaimable by another worker.
    """

    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    DEAD_LETTER = "dead_letter"


ACTIVE_JOB_STATES: frozenset[JobState] = frozenset({JobState.QUEUED, JobState.RUNNING})
TERMINAL_JOB_STATES: frozenset[JobState] = frozenset(
    {JobState.SUCCEEDED, JobState.FAILED, JobState.CANCELLED, JobState.DEAD_LETTER}
)
