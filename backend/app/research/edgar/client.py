"""httpx client for SEC EDGAR (public JSON only).

Guarantees (blueprint 5.3 and the section 9 egress allowlist):

* A descriptive ``User-Agent`` with a contact e-mail is required; there is no default, so live
  requests are refused (:class:`EdgarConfigError`) until it is configured.
* Only ``https`` URLs on :data:`~app.research.edgar.cik.ALLOWED_HOSTS`; redirects are followed
  manually and only to allowlisted hosts (anything else raises :class:`EdgarRedirectError`).
* Every request (retries and redirects included) takes a slot of the shared rate limiter.
* HTTP 429 / 5xx / transport errors / undecodable compressed bodies are retried with exponential
  backoff (``Retry-After`` honoured, capped) for a bounded number of attempts.
* Conditional requests (``If-None-Match`` / ``If-Modified-Since``) against the response cache; a
  304 serves the cached body. A cached entry validated within ``cache_ttl`` is served without
  any request at all. :meth:`EdgarClient.get_json` only stores and serves bodies that parse.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from app.research.edgar.cache import CachedResponse, ResponseCache
from app.research.edgar.cik import ALLOWED_HOSTS
from app.research.edgar.ratelimit import RateLimiter

logger = logging.getLogger("app.research.edgar")

MAX_BODY_BYTES = 128 * 1024 * 1024
MAX_REDIRECTS = 3
RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
_REDIRECT_STATUS = frozenset({301, 302, 303, 307, 308})
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_UA_RE = re.compile(r"^[\x20-\x7e]{8,200}$")


class EdgarError(Exception):
    """Base class; ``code`` is a stable, sanitized error code."""

    code = "sec_error"


class EdgarConfigError(EdgarError):
    code = "sec_user_agent_missing"


class EdgarHostError(EdgarError):
    code = "sec_host_not_allowed"


class EdgarRedirectError(EdgarError):
    code = "sec_redirect_rejected"


class EdgarNotFoundError(EdgarError):
    code = "sec_not_found"


class EdgarUnavailableError(EdgarError):
    """Retries exhausted (429/5xx/transport errors): try again later."""

    code = "sec_unavailable"


class EdgarHttpError(EdgarError):
    code = "sec_http_error"

    def __init__(self, status_code: int) -> None:
        super().__init__(f"sec_http_{status_code}")
        self.status_code = status_code


def validate_user_agent(value: str | None) -> str:
    """SEC fair access: a descriptive agent with a contact e-mail. Raises when missing/invalid."""
    text = (value or "").strip()
    if not _UA_RE.match(text) or not _EMAIL_RE.search(text) or " " not in text:
        raise EdgarConfigError("sec_user_agent_missing")
    return text


def check_url(url: str) -> None:
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or parts.hostname not in ALLOWED_HOSTS
        or parts.username is not None
        or parts.password is not None
        or parts.port not in (None, 443)
    ):
        raise EdgarHostError("sec_host_not_allowed")


def utcnow() -> datetime:
    return datetime.now(UTC)


def _parse_json(body: bytes) -> Any:
    return json.loads(body, parse_float=Decimal)


def _keep_bytes(body: bytes) -> bytes:
    return body


@dataclass(frozen=True)
class FetchResult:
    """A source document plus its provenance."""

    url: str
    body: bytes
    content_sha256: str
    fetched_at: datetime
    validated_at: datetime
    etag: str | None
    last_modified: str | None
    #: ``network`` (200 body), ``not_modified`` (304, cached body) or ``cache`` (TTL hit).
    origin: str

    def json(self) -> Any:
        return _parse_json(self.body)

    def provenance(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "content_sha256": self.content_sha256,
            "fetched_at": self.fetched_at.isoformat(),
            "validated_at": self.validated_at.isoformat(),
            "etag": self.etag,
            "last_modified": self.last_modified,
            "origin": self.origin,
        }


def _retry_after(response: httpx.Response) -> float | None:
    raw = response.headers.get("Retry-After")
    if raw is None:
        return None
    try:
        return max(0.0, float(raw.strip()))
    except ValueError:
        return None  # HTTP-date form: fall back to exponential backoff


class EdgarClient:
    def __init__(
        self,
        *,
        user_agent: str | None,
        cache: ResponseCache,
        limiter: RateLimiter,
        cache_ttl: timedelta = timedelta(hours=1),
        max_attempts: int = 4,
        backoff_base_seconds: float = 1.0,
        max_backoff_seconds: float = 60.0,
        timeout_seconds: float = 30.0,
        clock: Callable[[], datetime] = utcnow,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.user_agent = validate_user_agent(user_agent)
        self._cache = cache
        self._limiter = limiter
        self._ttl = cache_ttl
        self._max_attempts = max(1, max_attempts)
        self._backoff_base = backoff_base_seconds
        self._max_backoff = max_backoff_seconds
        self._clock = clock
        self._http = httpx.Client(
            transport=transport,
            follow_redirects=False,
            timeout=timeout_seconds,
            headers={
                "User-Agent": self.user_agent,
                "Accept": "application/json",
                "Accept-Encoding": "gzip, deflate",
            },
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> EdgarClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def get(self, url: str) -> FetchResult:
        return self._fetch(url, _keep_bytes)[1]

    def get_json(self, url: str) -> tuple[Any, FetchResult]:
        return self._fetch(url, _parse_json)

    def _fetch[T](self, url: str, parse: Callable[[bytes], T]) -> tuple[T, FetchResult]:
        """Fetch through the cache. A body that ``parse`` rejects (``ValueError``) is never stored,
        and an already stored one is ignored: neither served nor revalidated."""
        check_url(url)
        cached = self._cache.get(url)
        if cached is not None:
            try:
                cached_doc = parse(cached.body)
            except ValueError:
                logger.warning("sec_cache_unparseable", extra={"url": url})
                cached = None
        now = self._clock()
        if cached is not None and now - cached.validated_at < self._ttl:
            return cached_doc, self._from_cache(cached, "cache")

        headers: dict[str, str] = {}
        if cached is not None:
            if cached.etag:
                headers["If-None-Match"] = cached.etag
            if cached.last_modified:
                headers["If-Modified-Since"] = cached.last_modified

        response, body = self._send(url, headers)
        now = self._clock()
        if response.status_code == 304:
            if cached is None:
                raise EdgarHttpError(304)
            self._cache.touch(url, now)
            logger.info("sec_fetch", extra={"url": url, "status": 304})
            return cached_doc, self._from_cache(cached, "not_modified", validated_at=now)
        if response.status_code == 404:
            raise EdgarNotFoundError("sec_not_found")
        if response.status_code != 200:
            raise EdgarHttpError(response.status_code)
        try:
            doc = parse(body)
        except ValueError:  # e.g. an HTML error page served with status 200
            raise EdgarHttpError(502) from None

        entry = CachedResponse(
            url=url,
            body=body,
            content_sha256=hashlib.sha256(body).hexdigest(),
            fetched_at=now,
            validated_at=now,
            etag=response.headers.get("ETag"),
            last_modified=response.headers.get("Last-Modified"),
            content_type=response.headers.get("Content-Type"),
        )
        self._cache.put(entry)
        logger.info("sec_fetch", extra={"url": url, "status": 200, "bytes": len(body)})
        return doc, self._from_cache(entry, "network")

    @staticmethod
    def _from_cache(
        entry: CachedResponse, origin: str, *, validated_at: datetime | None = None
    ) -> FetchResult:
        return FetchResult(
            url=entry.url,
            body=entry.body,
            content_sha256=entry.content_sha256,
            fetched_at=entry.fetched_at,
            validated_at=validated_at or entry.validated_at,
            etag=entry.etag,
            last_modified=entry.last_modified,
            origin=origin,
        )

    def _backoff(self, attempt: int, response: httpx.Response | None) -> float:
        delay = self._backoff_base * (2 ** (attempt - 1))
        if response is not None:
            hinted = _retry_after(response)
            if hinted is not None:
                delay = max(delay, hinted)
        return min(delay, self._max_backoff)

    @staticmethod
    def _read_limited(response: httpx.Response) -> bytes:
        """Read a streamed body, stopping as soon as it exceeds ``MAX_BODY_BYTES``.

        The count is of decoded (decompressed) bytes, so it bounds memory, not just the wire.
        """
        chunks: list[bytes] = []
        total = 0
        for chunk in response.iter_bytes():
            total += len(chunk)
            if total > MAX_BODY_BYTES:
                raise EdgarHttpError(413)
            chunks.append(chunk)
        return b"".join(chunks)

    def _send(self, url: str, headers: dict[str, str]) -> tuple[httpx.Response, bytes]:
        """GET with rate limiting, bounded retries and allowlisted manual redirects.

        Returns the (closed) final response and its body; the body is read only for a 200.
        """
        attempt = 0
        redirects = 0
        target = url
        while True:
            attempt += 1
            self._limiter.acquire()
            response: httpx.Response | None = None
            body = b""
            try:
                request = self._http.build_request("GET", target, headers=headers)
                response = self._http.send(request, stream=True)
                try:
                    if response.status_code == 200:
                        body = self._read_limited(response)
                finally:
                    response.close()
            except (httpx.TransportError, httpx.DecodingError) as exc:
                # A body that broke off mid-read or does not decompress is retried like a lost
                # request.
                response = None
                logger.warning(
                    "sec_transport_error", extra={"url": target, "exc_type": type(exc).__name__}
                )
            if response is not None and response.status_code in _REDIRECT_STATUS:
                location = response.headers.get("Location")
                redirects += 1
                if not location or redirects > MAX_REDIRECTS:
                    raise EdgarRedirectError("sec_redirect_rejected")
                next_url = urljoin(target, location)
                try:
                    check_url(next_url)
                except EdgarHostError:
                    raise EdgarRedirectError("sec_redirect_rejected") from None
                target = next_url
                attempt -= 1  # a redirect is not a failed attempt
                continue
            if response is not None and response.status_code not in RETRYABLE_STATUS:
                return response, body
            if attempt >= self._max_attempts:
                raise EdgarUnavailableError("sec_unavailable")
            delay = self._backoff(attempt, response)
            logger.warning(
                "sec_retry",
                extra={
                    "url": target,
                    "status": response.status_code if response is not None else None,
                    "attempt": attempt,
                    "delay_s": delay,
                },
            )
            self._limiter.penalize(delay)
