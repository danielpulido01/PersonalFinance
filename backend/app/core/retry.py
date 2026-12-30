"""One retry loop for the outbound HTTP clients of SEC and FRED (tenacity underneath).

A client's attempt raises :class:`RetryableError` for a failure worth another try; anything else
it raises ends the call at once. :func:`call_with_retries` repeats the attempt as its
:class:`RetryPolicy` allows. The numbers come from the settings of each provider.

Nothing here sees a raw URL or a response: errors are fixed text, and only what a client put in
:class:`RetryableError` is logged, so a client whose URL holds a key passes a masked one.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final

import httpx2
from tenacity import RetryCallState, Retrying, retry_if_exception_type

from app.core.http import exponential_backoff

#: The request was lost, or the reply broke off or does not decompress.
CONNECTION_ERRORS: Final = (httpx2.TransportError, httpx2.DecodingError)


class RetryableError(Exception):
    """This attempt failed but may be repeated. ``safe_url`` is logged: mask it first."""

    def __init__(
        self, safe_url: str, *, status: int | None = None, retry_after: float | None = None
    ) -> None:
        super().__init__("retryable")
        self.safe_url = safe_url
        self.status = status
        self.retry_after = retry_after


class _OutOfTimeError(Exception):
    """The time limit passed before a retry could be sent."""


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """How often and how long to retry. All times in seconds."""

    #: Including the first one.
    max_attempts: int
    #: Wait after the first failure; each later wait is ``backoff_multiplier`` times longer.
    backoff_seconds: float
    backoff_multiplier: float
    #: No wait is longer, whatever ``Retry-After`` asks for.
    max_backoff_seconds: float
    #: No retry starts later than this, counted from the start of the call.
    time_limit_seconds: float
    #: Whether a ``Retry-After`` shorter than our own backoff is used instead of it.
    accept_shorter_retry_after: bool = False

    def __post_init__(self) -> None:
        times = (self.backoff_seconds, self.max_backoff_seconds, self.time_limit_seconds)
        if (
            self.max_attempts < 1
            or not all(math.isfinite(t) and t > 0 for t in times)
            or not (math.isfinite(self.backoff_multiplier) and self.backoff_multiplier >= 1)
        ):
            raise ValueError("invalid retry policy")

    def delay(self, attempt: int, retry_after: float | None) -> float:
        """The wait after failed attempt ``attempt`` (1-based)."""
        own = exponential_backoff(
            attempt,
            base=self.backoff_seconds,
            cap=self.max_backoff_seconds,
            multiplier=self.backoff_multiplier,
        )
        if retry_after is None:
            return own
        wanted = retry_after if self.accept_shorter_retry_after else max(own, retry_after)
        return min(wanted, self.max_backoff_seconds)


class TimeLimit:
    """The time left for retries, from now. Several calls may share one."""

    def __init__(self, seconds: float, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._end = clock() + seconds

    def remaining(self) -> float:
        return self._end - self._clock()

    def request_timeout(self, attempt: int, normal: float) -> float:
        """The HTTP timeout for this attempt, asked for right before sending. The first attempt
        always gets the normal one; a retry gets no more than the time left."""
        if attempt == 1:
            return normal
        remaining = self.remaining()
        if remaining <= 0:
            raise _OutOfTimeError
        return min(normal, remaining)


def call_with_retries[T](
    attempt: Callable[[int], T],
    *,
    policy: RetryPolicy,
    limit: TimeLimit,
    sleep: Callable[[float], None],
    logger: logging.Logger,
    event: str,
    on_out_of_time: Callable[[float], None] | None = None,
) -> T:
    """``attempt(number)`` until it returns, or raise its last :class:`RetryableError`.

    Gives up after ``policy.max_attempts``, or as soon as the next wait would not end within
    ``limit``: the server's ``Retry-After`` is never cut short to squeeze in one more request.
    ``on_out_of_time`` then gets the wait that was not made.
    """
    number = 0
    last: RetryableError | None = None

    def next_attempt() -> T:
        nonlocal number, last
        number += 1
        try:
            return attempt(number)
        except RetryableError as exc:
            last = exc
            raise
        except _OutOfTimeError:
            assert last is not None  # noqa: S101 - only a retry can be out of time
            raise last from None

    def log(state: RetryCallState, name: str) -> None:
        assert last is not None  # noqa: S101 - only called after a failure
        logger.warning(
            name,
            extra={
                "url": last.safe_url,
                "status": last.status,
                "attempt": state.attempt_number,
                "delay_s": state.upcoming_sleep,
            },
        )

    def give_up(state: RetryCallState) -> T:
        assert last is not None  # noqa: S101 - only called after a failure
        if state.attempt_number < policy.max_attempts:
            log(state, f"{event}_out_of_time")
            if on_out_of_time is not None:
                on_out_of_time(state.upcoming_sleep)
        raise last

    retrying = Retrying(
        retry=retry_if_exception_type(RetryableError),
        wait=lambda state: policy.delay(state.attempt_number, last.retry_after if last else None),
        stop=lambda state: (
            state.attempt_number >= policy.max_attempts or state.upcoming_sleep >= limit.remaining()
        ),
        before_sleep=lambda state: log(state, event),
        sleep=sleep,
        retry_error_callback=give_up,
    )
    return retrying(next_attempt)
