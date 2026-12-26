"""Process-wide rate limiter shared by every SEC request (blueprint 5.3: 2 req/s + backoff)."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable


class RateLimiter:
    """Evenly spaced slots (``1 / rate`` seconds apart), thread-safe.

    :meth:`acquire` reserves the next slot and sleeps until it. :meth:`penalize` pushes every
    future slot back (server back-off after HTTP 429/5xx), so all callers slow down together.
    """

    def __init__(
        self,
        requests_per_second: float,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if requests_per_second <= 0:
            raise ValueError("rate must be positive")
        self.requests_per_second = requests_per_second
        self.interval = 1.0 / requests_per_second
        self._clock = clock
        self._sleep = sleep
        self._next = float("-inf")
        self._lock = threading.Lock()

    def acquire(self) -> float:
        """Wait for the next slot; returns the seconds waited."""
        with self._lock:
            now = self._clock()
            slot = max(now, self._next)
            self._next = slot + self.interval
        wait = slot - now
        if wait > 0:
            self._sleep(wait)
        return wait

    def penalize(self, seconds: float) -> None:
        """Delay the next slot to at least ``seconds`` from now."""
        with self._lock:
            self._next = max(self._next, self._clock() + max(0.0, seconds))


_shared: dict[float, RateLimiter] = {}
_shared_lock = threading.Lock()


def shared_sec_limiter(requests_per_second: float) -> RateLimiter:
    """The process-wide limiter for SEC hosts (one per configured rate)."""
    with _shared_lock:
        limiter = _shared.get(requests_per_second)
        if limiter is None:
            limiter = _shared[requests_per_second] = RateLimiter(requests_per_second)
        return limiter
