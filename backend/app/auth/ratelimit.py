"""In-process login throttling (failed attempts per client within a sliding window).

The app is a single local process, so memory is enough; state resets on restart. A global
bucket also caps failures across all clients (single owner: one account to protect).
"""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from collections.abc import Callable

from fastapi import Request

GLOBAL_KEY = "*"
GLOBAL_MULTIPLIER = 4


class LoginRateLimiter:
    def __init__(
        self,
        max_failures: int,
        window_seconds: float,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_failures = max_failures
        self.window_seconds = window_seconds
        self._clock = clock
        self._failures: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def _prune(self, key: str, now: float) -> deque[float]:
        bucket = self._failures.setdefault(key, deque())
        while bucket and bucket[0] <= now - self.window_seconds:
            bucket.popleft()
        return bucket

    def _limit(self, key: str) -> int:
        return self.max_failures * GLOBAL_MULTIPLIER if key == GLOBAL_KEY else self.max_failures

    def retry_after(self, client: str) -> int | None:
        """Seconds until ``client`` may try again, or None if it is not throttled."""
        with self._lock:
            now = self._clock()
            waits = []
            for key in (client, GLOBAL_KEY):
                bucket = self._prune(key, now)
                if len(bucket) >= self._limit(key):
                    waits.append(bucket[0] + self.window_seconds - now)
            return max(1, math.ceil(max(waits))) if waits else None

    def record_failure(self, client: str) -> None:
        with self._lock:
            now = self._clock()
            for key in (client, GLOBAL_KEY):
                self._prune(key, now).append(now)

    def reset(self, client: str) -> None:
        with self._lock:
            self._failures.pop(client, None)


def login_limiter(request: Request) -> LoginRateLimiter:
    """The app's one limiter, shared by every route that checks the owner's password."""
    limiter: LoginRateLimiter = request.app.state.login_limiter
    return limiter


def client_key(request: Request) -> str:
    return request.client.host if request.client else "unknown"
