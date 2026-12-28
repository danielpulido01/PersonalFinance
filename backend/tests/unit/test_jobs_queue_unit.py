"""Pure parts of the job queue: backoff, codes and the handler registry."""

import pytest

from app.jobs.enums import TERMINAL_JOB_STATES, JobState
from app.jobs.queue import BACKOFF_CAP_SECONDS, backoff_seconds, safe_code
from app.jobs.registry import JobRegistry, PermanentJobError, RetryableJobError
from app.jobs.worker import default_registry


def test_backoff_is_exponential_and_capped() -> None:
    assert [backoff_seconds(n) for n in (1, 2, 3, 4)] == [2.0, 4.0, 8.0, 16.0]
    assert backoff_seconds(40) == BACKOFF_CAP_SECONDS
    assert backoff_seconds(3, base=1, cap=5) == 4
    with pytest.raises(ValueError, match="attempt"):
        backoff_seconds(0)


def test_safe_code_never_stores_free_text() -> None:
    assert safe_code("provider_unavailable") == "provider_unavailable"
    assert safe_code("Connection to 10.0.0.1 failed: password=x") == "handler_error"


def test_dead_letter_is_terminal() -> None:
    assert JobState.DEAD_LETTER in TERMINAL_JOB_STATES
    assert JobState.QUEUED not in TERMINAL_JOB_STATES


def test_registry() -> None:
    registry = JobRegistry()

    @registry.register("demo.job")
    def handler(_session: object, _ctx: object) -> None:
        return None

    assert registry.get("demo.job") is handler
    assert registry.get("missing") is None
    assert registry.job_types == frozenset({"demo.job"})
    with pytest.raises(ValueError, match="duplicate"):
        registry.add("demo.job", handler)
    assert default_registry().job_types == {
        "import.parse",
        "settings.backup",
        "retention.raw_sources",
        "ibkr.flex_sync",
    }


def test_error_retryability() -> None:
    assert RetryableJobError("x").retryable is True
    assert PermanentJobError("x").retryable is False
