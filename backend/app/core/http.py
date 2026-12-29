"""Shared safety rules for outbound HTTP (SEC, FRED and IBKR; one tested copy).

* :func:`check_url` - HTTPS on an allowlisted host, default port, no credentials in the URL.
* :func:`read_capped` - read a streamed body, never holding more than a byte limit in memory.
* :func:`retry_after_seconds` / :func:`exponential_backoff` - the numbers a retry delay is made of.
* :class:`RateLimiter` - evenly spaced requests and an optional limit per minute, shared by threads.

Each client keeps its own error types and decides what to retry. SEC and FRED share the retry loop
in :mod:`app.core.retry`; the IBKR client has its own, because it also polls. The errors raised
here are fixed text: a URL may hold an API key, so it must never reach an error message.
"""

from __future__ import annotations

import re
import threading
import time
from collections import deque
from collections.abc import Callable, Collection
from urllib.parse import urlsplit

import httpx2

_DIGITS_RE = re.compile(r"[0-9]{1,18}")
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


def read_capped(response: httpx2.Response, max_bytes: int) -> bytes:
    """Read a streamed body, raising :class:`ResponseTooLargeError` as soon as it is too large.

    A larger ``Content-Length`` is refused before anything is read. The count is of decoded
    (decompressed) bytes, so it bounds memory, not just the wire.
    """
    declared = response.headers.get("Content-Length", "")
    if _DIGITS_RE.fullmatch(declared) and int(declared) > max_bytes:
        raise ResponseTooLargeError()
    chunks: list[bytes] = []
    total = 0
    for chunk in response.iter_bytes():
        total += len(chunk)
        if total > max_bytes:
            raise ResponseTooLargeError()
        chunks.append(chunk)
    return b"".join(chunks)


def retry_after_seconds(response: httpx2.Response) -> float | None:
    """The ``Retry-After`` delay, or ``None`` when absent or not a plain number of seconds (the
    HTTP-date form is not supported: callers fall back to their own backoff)."""
    raw = response.headers.get("Retry-After", "").strip()
    return float(raw) if _DELAY_RE.fullmatch(raw) else None


def exponential_backoff(attempt: int, *, base: float, cap: float, multiplier: float = 2.0) -> float:
    """Delay after failed attempt ``attempt`` (1-based): ``base * multiplier**(attempt-1)``,
    capped."""
    if attempt < 1:
        raise ValueError("attempt must be >= 1")
    return float(min(cap, base * (multiplier ** min(attempt - 1, 32))))


class RateLimiter:
    """Evenly spaced requests (``1 / rate`` seconds apart), thread-safe. With ``per_minute``, also
    at most that many in any rolling 60 seconds.

    :meth:`acquire` waits for the next slot; callers are served one at a time, and the spacing is
    measured from when the previous caller was really let through. :meth:`penalize` pushes every
    future slot back (server back-off after HTTP 429/5xx), so all callers slow down together.
    """

    def __init__(
        self,
        requests_per_second: float,
        *,
        per_minute: int | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if requests_per_second <= 0:
            raise ValueError("rate must be positive")
        if per_minute is not None and per_minute < 1:
            raise ValueError("per_minute must be >= 1")
        self.interval = 1.0 / requests_per_second
        self._clock = clock
        self._sleep = sleep
        self._next = float("-inf")
        self._per_minute = per_minute
        self._sent: deque[float] = deque(maxlen=per_minute or 0)  # the last per_minute requests
        self._turn = threading.Lock()  # held while waiting
        self._state = threading.Lock()  # guards _next and _sent; never held while waiting

    def acquire(self) -> None:
        """Wait for the next slot and take it."""
        with self._turn:
            with self._state:
                now = self._clock()
                slot = max(now, self._next)
                if self._per_minute is not None and len(self._sent) == self._per_minute:
                    slot = max(slot, self._sent[0] + 60.0)
            wait = slot - now
            if wait > 0:
                self._sleep(wait)
            with self._state:
                sent = max(slot, self._clock())
                self._sent.append(sent)
                self._next = max(self._next, sent + self.interval)

    def penalize(self, seconds: float) -> None:
        """Delay the next slot to at least ``seconds`` from now."""
        with self._state:
            self._next = max(self._next, self._clock() + max(0.0, seconds))
