"""Shared safety rules for outbound HTTP (SEC and FRED; one tested copy instead of one per client).

* :func:`check_url` - HTTPS on an allowlisted host, default port, no credentials in the URL.
* :func:`read_capped` - read a streamed body, never holding more than a byte limit in memory.
* :func:`retry_after_seconds` / :func:`exponential_backoff` - the numbers a retry delay is made of.
* :class:`RateLimiter` - evenly spaced requests, shared by threads.

Each client keeps its own error types and decides what to retry and how long to wait (they differ
on purpose), using tenacity for the loop. The errors raised here are fixed text: a URL may hold an
API key, so it must never reach an error message.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable, Collection
from urllib.parse import urlsplit

import httpx

_DELAY_RE = re.compile(r"[0-9]{1,18}(\.[0-9]{1,18})?")


class UrlNotAllowedError(ValueError):
    """The URL is not HTTPS on an allowlisted host."""

    def __init__(self) -> None:
        super().__init__("url_not_allowed")


class ResponseTooLargeError(Exception):
    """The response body exceeds the caller's limit."""

    def __init__(self) -> None:
        super().__init__("response_too_large")


def check_url(url: str, allowed_hosts: Collection[str]) -> None:
    """Raise :class:`UrlNotAllowedError` unless ``url`` is ``https://<allowed host>[:443]/...``.

    ``allowed_hosts`` are exact, lower-case host names (no subdomain matching).
    """
    try:
        parts = urlsplit(url)
        allowed = (
            parts.scheme == "https"
            and parts.hostname in allowed_hosts
            and parts.username is None
            and parts.password is None
            and parts.port in (None, 443)
        )
    except ValueError:  # malformed host or port; the original message quotes the URL
        allowed = False
    if not allowed:
        raise UrlNotAllowedError()


def read_capped(response: httpx.Response, max_bytes: int) -> bytes:
    """Read a streamed body, raising :class:`ResponseTooLargeError` as soon as it is too large.

    The count is of decoded (decompressed) bytes, so it bounds memory, not just the wire.
    """
    chunks: list[bytes] = []
    total = 0
    for chunk in response.iter_bytes():
        total += len(chunk)
        if total > max_bytes:
            raise ResponseTooLargeError()
        chunks.append(chunk)
    return b"".join(chunks)


def retry_after_seconds(response: httpx.Response) -> float | None:
    """The ``Retry-After`` delay, or ``None`` when absent or not a plain number of seconds (the
    HTTP-date form is not supported: callers fall back to their own backoff)."""
    raw = response.headers.get("Retry-After", "").strip()
    return float(raw) if _DELAY_RE.fullmatch(raw) else None


def exponential_backoff(attempt: int, *, base: float, cap: float) -> float:
    """Delay after failed attempt ``attempt`` (1-based): ``base * 2**(attempt-1)``, capped."""
    if attempt < 1:
        raise ValueError("attempt must be >= 1")
    return float(min(cap, base * (2 ** min(attempt - 1, 32))))


class RateLimiter:
    """Evenly spaced requests (``1 / rate`` seconds apart), thread-safe.

    :meth:`acquire` waits for the next slot; callers are served one at a time, and the spacing is
    measured from when the previous caller was really let through. :meth:`penalize` pushes every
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
        self.interval = 1.0 / requests_per_second
        self._clock = clock
        self._sleep = sleep
        self._next = float("-inf")
        self._turn = threading.Lock()  # held while waiting
        self._state = threading.Lock()  # guards _next; never held while waiting

    def acquire(self) -> None:
        """Wait for the next slot and take it."""
        with self._turn:
            with self._state:
                now = self._clock()
                slot = max(now, self._next)
            wait = slot - now
            if wait > 0:
                self._sleep(wait)
            with self._state:
                self._next = max(self._next, max(slot, self._clock()) + self.interval)

    def penalize(self, seconds: float) -> None:
        """Delay the next slot to at least ``seconds`` from now."""
        with self._state:
            self._next = max(self._next, self._clock() + max(0.0, seconds))
