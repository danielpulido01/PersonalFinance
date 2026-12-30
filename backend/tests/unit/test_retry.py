"""The shared retry loop and its settings (issue #142). Synthetic, no network, no real waiting."""

from __future__ import annotations

import logging
from dataclasses import replace

import httpx2
import pytest
import respx
from pydantic import ValidationError
from sqlalchemy.orm import sessionmaker

from app.core.retry import RetryableError, RetryPolicy, TimeLimit, call_with_retries
from app.research.edgar import client as edgar
from app.research.fred import client as fred
from tests.support.api import make_settings
from tests.support.fred_fixtures import FAKE_KEY, FRED

POLICY = RetryPolicy(
    max_attempts=4,
    backoff_seconds=1.0,
    backoff_multiplier=3.0,
    max_backoff_seconds=5.0,
    time_limit_seconds=100.0,
)


def _run(policy: RetryPolicy, error: Exception) -> tuple[list[int], list[float]]:
    """Attempts and waits when every attempt raises ``error``."""
    attempts: list[int] = []
    now = [0.0]
    sleeps: list[float] = []

    def attempt(number: int) -> None:
        attempts.append(number)
        raise error

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    with pytest.raises(type(error)) as info:
        call_with_retries(
            attempt,
            policy=policy,
            limit=TimeLimit(policy.time_limit_seconds, lambda: now[0]),
            sleep=sleep,
            logger=logging.getLogger("app.test"),
            event="test_retry",
        )
    assert info.value is error
    return attempts, sleeps


def test_attempts_growth_and_longest_wait_follow_the_policy() -> None:
    assert _run(POLICY, RetryableError("u")) == ([1, 2, 3, 4], [1.0, 3.0, 5.0])
    assert _run(replace(POLICY, max_attempts=1), RetryableError("u")) == ([1], [])
    assert _run(replace(POLICY, time_limit_seconds=4.5), RetryableError("u")) == ([1, 2, 3], [1, 3])


def test_other_errors_are_raised_at_once() -> None:
    assert _run(POLICY, ValueError("synthetic")) == ([1], [])


@pytest.mark.parametrize(
    "bad",
    [
        {"max_attempts": 0},
        {"backoff_seconds": -1.0},
        {"backoff_multiplier": 0.5},
        {"max_backoff_seconds": float("inf")},
        {"time_limit_seconds": float("nan")},
    ],
)
def test_policy_refuses_useless_numbers(bad: dict[str, float]) -> None:
    with pytest.raises(ValueError, match="invalid retry policy"):
        replace(POLICY, **bad)  # type: ignore[arg-type]


@pytest.mark.parametrize("provider", ["fred", "sec"])
@pytest.mark.parametrize(
    ("name", "values"),
    [
        ("max_attempts", ["-1", "0", "11", "inf"]),
        ("backoff_seconds", ["-1", "0", "301", "inf", "nan"]),
        ("backoff_multiplier", ["-1", "0.5", "11", "inf", "nan"]),
        ("backoff_max_seconds", ["-1", "0", "301", "inf", "nan"]),
        ("retry_time_limit_seconds", ["-1", "0", "3601", "inf", "nan"]),
    ],
)
def test_settings_are_bounded(provider: str, name: str, values: list[str]) -> None:
    for value in values:
        with pytest.raises(ValidationError):
            make_settings(**{f"{provider}_{name}": value})


def test_fred_time_limit_stays_below_the_web_server_limit() -> None:
    with pytest.raises(ValidationError):
        make_settings(fred_retry_time_limit_seconds=91)


def _configured(**settings: object) -> tuple[RetryPolicy, RetryPolicy]:
    values = make_settings(
        fred_api_key=FAKE_KEY, sec_user_agent="Synthetic Test test-owner@example.com", **settings
    )
    with fred.build_fred_client(values) as client:
        fred_policy = client._retry
    with edgar.build_edgar_client(values, sessionmaker()) as sec_client:
        return fred_policy, sec_client._retry


def test_default_settings_are_the_client_defaults() -> None:
    assert _configured() == (fred.DEFAULT_RETRY, edgar.DEFAULT_RETRY)


def test_settings_reach_each_client_separately() -> None:
    numbers = {
        "max_attempts": 7,
        "backoff_seconds": 1.5,
        "backoff_multiplier": 3.0,
        "backoff_max_seconds": 20.0,
        "retry_time_limit_seconds": 40.0,
    }
    expected = {
        "max_attempts": 7,
        "backoff_seconds": 1.5,
        "backoff_multiplier": 3.0,
        "max_backoff_seconds": 20.0,
        "time_limit_seconds": 40.0,
    }
    fred_policy, sec_policy = _configured(**{f"fred_{k}": v for k, v in numbers.items()})
    assert fred_policy == replace(fred.DEFAULT_RETRY, **expected)  # type: ignore[arg-type]
    assert sec_policy == edgar.DEFAULT_RETRY
    fred_policy, sec_policy = _configured(**{f"sec_{k}": v for k, v in numbers.items()})
    assert fred_policy == fred.DEFAULT_RETRY
    assert sec_policy == replace(edgar.DEFAULT_RETRY, **expected)  # type: ignore[arg-type]


@respx.mock
def test_one_configured_attempt_means_no_retry() -> None:
    route = respx.get(f"{FRED}/series").mock(side_effect=httpx2.ConnectError("synthetic"))
    with (
        fred.build_fred_client(make_settings(fred_api_key=FAKE_KEY, fred_max_attempts=1)) as client,
        pytest.raises(fred.FredUnavailableError),
    ):
        client.get_series("DGS10")
    assert route.call_count == 1
