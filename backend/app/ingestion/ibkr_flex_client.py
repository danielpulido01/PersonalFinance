"""Read-only IBKR Flex Web Service client (documented v3 two-step flow, blueprint section 5.1).

1. ``SendRequest?t=<token>&q=<queryId>&v=3[&fd=yyyyMMdd&td=yyyyMMdd]`` returns a
   ``FlexStatementResponse`` with ``Status`` and ``ReferenceCode`` (or ``ErrorCode``).
2. ``GetStatement?t=<token>&q=<referenceCode>&v=3`` returns the ``FlexQueryResponse`` XML, or a
   ``FlexStatementResponse`` warning while the statement is still being generated (1019).

Security
    * Only the configured, pinned IBKR host is contacted (HTTPS only); the ``Url`` element of a
      SendRequest response is ignored and redirects are never followed.
    * Responses are read with a byte cap and parsed with ``defusedxml`` (no DTDs, entities or
      external references). The statement bytes are returned *unchanged* so the caller can
      save them encrypted once and feed the exact same adapter as a manual XML upload.
    * The token and query id are URL parameters. They come from a secret file/env (never the
      database), are registered with :func:`app.core.redaction.register_secret` so every log
      handler masks them, and a :class:`~app.core.redaction.RedactionFilter` is installed on
      the ``httpx``/``httpcore`` loggers (which log full URLs). The client's own logs carry the
      step, host, path, HTTP status and IBKR error code only. Error messages are fixed strings
      and errors are raised ``from None`` so no httpx exception (whose text holds the URL)
      leaks through chaining.

Rate limiting and retries
    * :class:`FlexRateLimiter` (shared per token, process-wide) allows at most 1 request per
      second and 10 per minute, IBKR's documented SendRequest limit, applied conservatively to
      *every* Flex request.
    * Transient faults (HTTP 5xx/429, network errors, IBKR "try again" codes, rate limited) and
      "statement generation in progress" are retried with exponential backoff, at most
      ``max_attempts`` attempts per step; then :class:`FlexAttemptsExhaustedError`.
    * Expired/invalid tokens raise :class:`FlexTokenError`; other permanent faults
      :class:`FlexPermanentError`; unparsable responses :class:`FlexResponseError`.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit
from xml.etree.ElementTree import Element, ParseError

import defusedxml
import defusedxml.ElementTree as SafeET
import httpx
from pydantic import SecretStr

from app.core.config import Settings
from app.core.redaction import RedactionFilter, redact_text, register_secret

logger = logging.getLogger("app.ingestion.ibkr_flex")

API_VERSION: Final = "3"
DEFAULT_MAX_BYTES: Final = 15 * 1024 * 1024
#: IBKR documented SendRequest limits per token (applied to every Flex request).
MIN_INTERVAL_SECONDS: Final = 1.0
MAX_PER_MINUTE: Final = 10
BACKOFF_BASE_SECONDS: Final = 2.0
BACKOFF_CAP_SECONDS: Final = 60.0
#: Loggers of the HTTP stack that may print request URLs (with the token query parameter).
HTTP_LOGGERS: Final = (
    "httpx",
    "httpcore",
    "httpcore.connection",
    "httpcore.http11",
    "httpcore.http2",
    "httpcore.proxy",
)

# IBKR Flex Web Service error codes (v3 documentation).
TOKEN_EXPIRED_CODES: Final = frozenset({"1012"})
TOKEN_INVALID_CODES: Final = frozenset({"1015"})
PENDING_CODES: Final = frozenset({"1019"})
RATE_LIMIT_CODES: Final = frozenset({"1018"})
TRANSIENT_CODES: Final = frozenset({"1001", "1004", "1005", "1006", "1007", "1008", "1009", "1021"})
#: Everything else (1003 not available, 1010 legacy query, 1011 inactive account, 1013 IP
#: restriction, 1014 invalid query, 1016 invalid account, 1017 invalid reference code, 1020
#: invalid request, unknown codes) is permanent.
_PERMANENT_CODE_SLUGS: Final[dict[str, str]] = {
    "1003": "ibkr_flex_statement_unavailable",
    "1010": "ibkr_flex_legacy_query",
    "1011": "ibkr_flex_account_inactive",
    "1013": "ibkr_flex_ip_restricted",
    "1014": "ibkr_flex_query_invalid",
    "1016": "ibkr_flex_account_invalid",
    "1017": "ibkr_flex_reference_invalid",
    "1020": "ibkr_flex_request_invalid",
}


# --------------------------------------------------------------------------- errors


class FlexError(Exception):
    """Base error. ``code`` is a short slug (safe to store/log); the message is fixed text."""

    retryable = False

    def __init__(self, code: str, message: str, *, ibkr_code: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.ibkr_code = ibkr_code


class FlexNotConfiguredError(FlexError):
    def __init__(self) -> None:
        super().__init__(
            "ibkr_not_configured", "IBKR Flex Web Service credentials are not configured."
        )


class FlexConfigError(FlexError):
    """The endpoint configuration is unsafe (non-HTTPS or unpinned host)."""


class FlexTokenError(FlexError):
    """Expired (``ibkr_token_expired``) or invalid (``ibkr_token_invalid``) token: rotate it."""


class FlexPermanentError(FlexError):
    """A fault retrying will not fix (invalid query, IP restriction, redirect, HTTP 4xx...)."""


class FlexResponseError(FlexError):
    """The response is not a well-formed, safe Flex XML document."""


class FlexRetryableError(FlexError):
    """A transient fault (only raised internally; callers see the exhausted error)."""

    retryable = True


class FlexAttemptsExhaustedError(FlexError):
    """Transient faults/"not ready" persisted for every allowed attempt. Retry later."""

    retryable = True


# --------------------------------------------------------------------------- credentials


@dataclass(frozen=True)
class FlexCredentials:
    token: SecretStr
    query_id: SecretStr

    def __repr__(self) -> str:  # never print the values (SecretStr already masks them)
        return "FlexCredentials(token='**********', query_id='**********')"


def load_flex_credentials(settings: Settings) -> FlexCredentials:
    """Token from ``ibkr_flex_token_file`` (preferred) or ``ibkr_flex_token``; query id from
    ``ibkr_flex_query_id``. Never from the database. Raises :class:`FlexNotConfiguredError`."""
    token: str | None = None
    if settings.ibkr_flex_token_file is not None:
        try:
            token = Path(settings.ibkr_flex_token_file).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            raise FlexNotConfiguredError() from None
    elif settings.ibkr_flex_token is not None:
        token = settings.ibkr_flex_token.get_secret_value().strip()
    query_id = (
        settings.ibkr_flex_query_id.get_secret_value().strip()
        if settings.ibkr_flex_query_id is not None
        else ""
    )
    if not token or not query_id:
        raise FlexNotConfiguredError()
    register_secret(token)
    register_secret(query_id)
    return FlexCredentials(token=SecretStr(token), query_id=SecretStr(query_id))


def flex_configured(settings: Settings) -> bool:
    try:
        load_flex_credentials(settings)
    except FlexNotConfiguredError:
        return False
    return True


# --------------------------------------------------------------------------- rate limiting


class FlexRateLimiter:
    """At most one request per ``min_interval`` and ``per_minute`` per rolling 60 s window."""

    def __init__(
        self,
        *,
        min_interval: float = MIN_INTERVAL_SECONDS,
        per_minute: int = MAX_PER_MINUTE,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.min_interval = min_interval
        self.per_minute = per_minute
        self._clock = clock
        self._sleep = sleep
        self._sent: deque[float] = deque()
        self._lock = threading.Lock()

    def acquire(self) -> None:
        # The lock is held while waiting: callers sharing a token are served one at a time.
        with self._lock:
            while True:
                now = self._clock()
                while self._sent and now - self._sent[0] >= 60.0:
                    self._sent.popleft()
                wait = 0.0
                if self._sent:
                    wait = self._sent[-1] + self.min_interval - now
                if len(self._sent) >= self.per_minute:
                    wait = max(wait, self._sent[0] + 60.0 - now)
                if wait <= 0:
                    self._sent.append(now)
                    return
                self._sleep(wait)


_limiters: dict[str, FlexRateLimiter] = {}
_limiters_lock = threading.Lock()


def shared_limiter(token: SecretStr) -> FlexRateLimiter:
    """The process-wide limiter for this token (keyed by a hash, never the token itself)."""
    key = hashlib.sha256(token.get_secret_value().encode()).hexdigest()
    with _limiters_lock:
        limiter = _limiters.get(key)
        if limiter is None:
            limiter = _limiters[key] = FlexRateLimiter()
        return limiter


# --------------------------------------------------------------------------- responses


@dataclass(frozen=True)
class FlexStatement:
    """The exact statement bytes as received, with the periods the statements report."""

    data: bytes
    sha256: str
    period_start: date | None
    period_end: date | None


@dataclass(frozen=True)
class _Envelope:
    status: str
    reference_code: str | None
    error_code: str | None


def _parse_xml(data: bytes) -> Element:
    try:
        root: Element = SafeET.fromstring(
            data, forbid_dtd=True, forbid_entities=True, forbid_external=True
        )
    except defusedxml.DefusedXmlException:
        raise FlexResponseError(
            "ibkr_flex_forbidden_xml", "The Flex response uses forbidden XML constructs."
        ) from None
    except (ParseError, ValueError, UnicodeError):
        raise FlexResponseError(
            "ibkr_flex_malformed_response", "The Flex response is not well-formed XML."
        ) from None
    return root


def _child_text(root: Element, tag: str) -> str | None:
    el = root.find(tag)
    if el is None or el.text is None:
        return None
    return el.text.strip() or None


def _envelope(root: Element) -> _Envelope:
    status = _child_text(root, "Status")
    if status is None:
        raise FlexResponseError("ibkr_flex_malformed_response", "The Flex response has no status.")
    return _Envelope(
        status=status,
        reference_code=_child_text(root, "ReferenceCode"),
        error_code=_child_text(root, "ErrorCode"),
    )


def _flex_date(raw: str | None) -> date | None:
    if not raw:
        return None
    text = raw.split(";", 1)[0].replace("-", "")
    try:
        return date(int(text[0:4]), int(text[4:6]), int(text[6:8])) if len(text) == 8 else None
    except ValueError:
        return None


def _statement_period(root: Element) -> tuple[date | None, date | None]:
    starts: list[date] = []
    ends: list[date] = []
    for stmt in root.iter("FlexStatement"):
        start, end = _flex_date(stmt.get("fromDate")), _flex_date(stmt.get("toDate"))
        if start is None or end is None:
            return None, None  # a statement without a period: coverage unknown
        starts.append(start)
        ends.append(end)
    if not starts:
        return None, None
    return min(starts), max(ends)


def _error_for_code(code: str | None) -> FlexError:
    """Classify an IBKR ErrorCode (``Status`` Warn/Fail)."""
    if code in TOKEN_EXPIRED_CODES:
        return FlexTokenError(
            "ibkr_token_expired", "The Flex token has expired; rotate it.", ibkr_code=code
        )
    if code in TOKEN_INVALID_CODES:
        return FlexTokenError(
            "ibkr_token_invalid", "The Flex token is invalid; check it.", ibkr_code=code
        )
    if code in PENDING_CODES:
        return FlexRetryableError(
            "ibkr_flex_statement_pending", "The statement is still being generated.", ibkr_code=code
        )
    if code in RATE_LIMIT_CODES:
        return FlexRetryableError(
            "ibkr_flex_rate_limited", "IBKR rejected the request as too frequent.", ibkr_code=code
        )
    if code in TRANSIENT_CODES:
        return FlexRetryableError(
            "ibkr_flex_transient", "IBKR could not serve the request right now.", ibkr_code=code
        )
    slug = _PERMANENT_CODE_SLUGS.get(code or "", "ibkr_flex_request_failed")
    return FlexPermanentError(slug, "IBKR refused the Flex request.", ibkr_code=code)


# --------------------------------------------------------------------------- client


def _install_http_log_redaction(secrets: Iterable[str]) -> None:
    for name in HTTP_LOGGERS:
        lg = logging.getLogger(name)
        existing = [f for f in lg.filters if isinstance(f, RedactionFilter)]
        if existing:
            continue
        lg.addFilter(RedactionFilter(secrets))


def _log_request(request: httpx.Request) -> None:
    # Host and path only: the query string carries the token.
    logger.debug(
        "ibkr_flex_http_request",
        extra={"method": request.method, "host": request.url.host, "path": request.url.path},
    )


def _log_response(response: httpx.Response) -> None:
    logger.debug(
        "ibkr_flex_http_response",
        extra={"host": response.request.url.host, "status": response.status_code},
    )


def backoff_delay(attempt: int, *, base: float, cap: float) -> float:
    """Delay after failed attempt ``attempt`` (1-based): ``base * 2**(attempt-1)``, capped."""
    return float(min(cap, base * (2 ** min(attempt - 1, 20))))


class IbkrFlexClient:
    """Two-step v3 Flex client. Use as a context manager (or call :meth:`close`)."""

    def __init__(
        self,
        credentials: FlexCredentials,
        *,
        base_url: str,
        allowed_hosts: Iterable[str],
        max_attempts: int = 6,
        max_bytes: int = DEFAULT_MAX_BYTES,
        timeout: float = 30.0,
        backoff_base: float = BACKOFF_BASE_SECONDS,
        backoff_cap: float = BACKOFF_CAP_SECONDS,
        limiter: FlexRateLimiter | None = None,
        sleep: Callable[[float], None] = time.sleep,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        parts = urlsplit(base_url)
        hosts = {h.lower() for h in allowed_hosts}
        if parts.scheme != "https" or (parts.hostname or "").lower() not in hosts:
            raise FlexConfigError(
                "ibkr_flex_unpinned_host", "The Flex base URL must be HTTPS on a pinned IBKR host."
            )
        if parts.query or parts.fragment or parts.username or parts.password:
            raise FlexConfigError("ibkr_flex_bad_base_url", "The Flex base URL is not valid.")
        if max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        self._credentials = credentials
        self._base = base_url.rstrip("/")
        self._host = (parts.hostname or "").lower()
        self.max_attempts = max_attempts
        self.max_bytes = max_bytes
        self.backoff_base = backoff_base
        self.backoff_cap = backoff_cap
        self._limiter = limiter or shared_limiter(credentials.token)
        self._sleep = sleep
        token = credentials.token.get_secret_value()
        query_id = credentials.query_id.get_secret_value()
        register_secret(token)
        register_secret(query_id)
        _install_http_log_redaction({token, query_id})
        self._http = httpx.Client(
            timeout=timeout,
            follow_redirects=False,
            transport=transport,
            headers={"User-Agent": "WealthIntelligence-FlexClient/1.0"},
            event_hooks={"request": [_log_request], "response": [_log_response]},
        )

    # -- lifecycle

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> IbkrFlexClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def __repr__(self) -> str:
        return f"IbkrFlexClient(host={self._host!r})"

    # -- public API

    def send_request(self, *, from_date: date | None = None, to_date: date | None = None) -> str:
        """Start statement generation; returns the reference code."""
        if (from_date is None) != (to_date is None):
            raise ValueError("from_date and to_date go together")
        if from_date is not None and to_date is not None and from_date > to_date:
            raise ValueError("from_date must not be after to_date")
        params = {
            "t": self._credentials.token.get_secret_value(),
            "q": self._credentials.query_id.get_secret_value(),
            "v": API_VERSION,
        }
        if from_date is not None and to_date is not None:
            params["fd"] = from_date.strftime("%Y%m%d")
            params["td"] = to_date.strftime("%Y%m%d")

        def handle(root: Element, _data: bytes) -> str:
            if root.tag != "FlexStatementResponse":
                raise FlexResponseError(
                    "ibkr_flex_unexpected_response", "Unexpected Flex SendRequest response."
                )
            env = _envelope(root)
            if env.status.lower() == "success":
                if not env.reference_code or not env.reference_code.isalnum():
                    raise FlexResponseError(
                        "ibkr_flex_malformed_response", "The Flex response has no reference code."
                    )
                return env.reference_code
            raise _error_for_code(env.error_code)

        reference = self._with_retries("send_request", "SendRequest", params, handle)
        register_secret(reference)
        return reference

    def get_statement(self, reference_code: str) -> FlexStatement:
        """Poll until the statement is ready (bounded attempts); returns its exact bytes."""
        params = {
            "t": self._credentials.token.get_secret_value(),
            "q": reference_code,
            "v": API_VERSION,
        }

        def handle(root: Element, data: bytes) -> FlexStatement:
            if root.tag == "FlexQueryResponse":
                start, end = _statement_period(root)
                return FlexStatement(
                    data=data,
                    sha256=hashlib.sha256(data).hexdigest(),
                    period_start=start,
                    period_end=end,
                )
            if root.tag == "FlexStatementResponse":
                env = _envelope(root)
                raise _error_for_code(env.error_code)
            raise FlexResponseError(
                "ibkr_flex_unexpected_response", "Unexpected Flex GetStatement response."
            )

        return self._with_retries("get_statement", "GetStatement", params, handle)

    def fetch_statement(
        self, *, from_date: date | None = None, to_date: date | None = None
    ) -> FlexStatement:
        """SendRequest then GetStatement."""
        return self.get_statement(self.send_request(from_date=from_date, to_date=to_date))

    # -- internals

    def _with_retries[T](
        self,
        step: str,
        endpoint: str,
        params: dict[str, str],
        handle: Callable[[Element, bytes], T],
    ) -> T:
        last: FlexError | None = None
        for attempt in range(1, self.max_attempts + 1):
            try:
                data = self._get(endpoint, params)
                return handle(_parse_xml(data), data)
            except FlexRetryableError as exc:
                last = exc
                logger.info(
                    "ibkr_flex_retry",
                    extra={
                        "step": step,
                        "attempt": attempt,
                        "error_code": exc.code,
                        "ibkr_code": exc.ibkr_code,
                    },
                )
                if attempt < self.max_attempts:
                    self._sleep(
                        backoff_delay(attempt, base=self.backoff_base, cap=self.backoff_cap)
                    )
            except FlexError as exc:
                logger.warning(
                    "ibkr_flex_failed",
                    extra={"step": step, "error_code": exc.code, "ibkr_code": exc.ibkr_code},
                )
                raise
        assert last is not None  # noqa: S101 - the loop ran at least once
        logger.warning(
            "ibkr_flex_attempts_exhausted",
            extra={"step": step, "attempts": self.max_attempts, "error_code": last.code},
        )
        raise FlexAttemptsExhaustedError(
            "ibkr_flex_attempts_exhausted",
            "The Flex service did not deliver within the allowed attempts.",
            ibkr_code=last.ibkr_code,
        )

    def _get(self, endpoint: str, params: dict[str, str]) -> bytes:
        self._limiter.acquire()
        url = f"{self._base}/{endpoint}"
        try:
            with self._http.stream("GET", url, params=params) as response:
                status = response.status_code
                if 300 <= status < 400:
                    raise FlexPermanentError(
                        "ibkr_flex_redirect_refused", "The Flex service redirected; refused."
                    )
                if status == 429:
                    raise FlexRetryableError(
                        "ibkr_flex_rate_limited", "The Flex service rate-limited the request."
                    )
                if status >= 500:
                    raise FlexRetryableError(
                        "ibkr_flex_transient", "The Flex service had a server error."
                    )
                if status != 200:
                    raise FlexPermanentError(
                        "ibkr_flex_http_error", "The Flex service rejected the request."
                    )
                declared = response.headers.get("content-length")
                if declared is not None and declared.isdigit() and int(declared) > self.max_bytes:
                    raise FlexResponseError(
                        "ibkr_flex_response_too_large", "The Flex response is too large."
                    )
                chunks: list[bytes] = []
                total = 0
                for chunk in response.iter_bytes():
                    total += len(chunk)
                    if total > self.max_bytes:
                        raise FlexResponseError(
                            "ibkr_flex_response_too_large", "The Flex response is too large."
                        )
                    chunks.append(chunk)
        except httpx.TimeoutException:
            raise FlexRetryableError("ibkr_flex_timeout", "The Flex service timed out.") from None
        except httpx.TransportError:
            raise FlexRetryableError(
                "ibkr_flex_network_error", "The Flex service could not be reached."
            ) from None
        except httpx.HTTPError:
            raise FlexPermanentError("ibkr_flex_http_error", "The Flex request failed.") from None
        return b"".join(chunks)


def build_flex_client(
    settings: Settings,
    *,
    credentials: FlexCredentials | None = None,
    sleep: Callable[[float], None] = time.sleep,
    limiter: FlexRateLimiter | None = None,
    transport: httpx.BaseTransport | None = None,
) -> IbkrFlexClient:
    """A client configured from settings (credentials from the secret file/env)."""
    return IbkrFlexClient(
        credentials or load_flex_credentials(settings),
        base_url=settings.ibkr_flex_base_url,
        allowed_hosts=settings.ibkr_flex_allowed_hosts,
        max_attempts=settings.ibkr_flex_max_attempts,
        max_bytes=settings.import_max_file_bytes,
        timeout=settings.ibkr_flex_timeout_seconds,
        limiter=limiter,
        sleep=sleep,
        transport=transport,
    )


def sanitize_error(exc: BaseException) -> str:
    """Fixed-text, redacted description of an error for logs/API (never a URL)."""
    if isinstance(exc, FlexError):
        return redact_text(str(exc))
    return type(exc).__name__
