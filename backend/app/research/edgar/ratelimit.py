"""Process-wide rate limiter shared by every SEC request (blueprint 5.3: 2 req/s + backoff)."""

from __future__ import annotations

import threading

from app.core.http import RateLimiter

_shared: dict[float, RateLimiter] = {}
_shared_lock = threading.Lock()


def shared_sec_limiter(requests_per_second: float) -> RateLimiter:
    """The process-wide limiter for SEC hosts (one per configured rate)."""
    with _shared_lock:
        limiter = _shared.get(requests_per_second)
        if limiter is None:
            limiter = _shared[requests_per_second] = RateLimiter(requests_per_second)
        return limiter
