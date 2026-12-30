"""HTTP client for the FRED API v1 (``/fred/series`` and ``/fred/series/observations``).

* Only ``https://api.stlouisfed.org`` is reachable: the base URL is validated and every
  outgoing request is checked against the allowlist (redirects are not followed).
* The user-provided API key is sent as the ``api_key`` query parameter (FRED's only option) and
  is masked in every logged URL and every error raised from here (:func:`redact_url` plus the
  literal key). Transport exceptions are re-raised without chaining so tracebacks never carry
  the raw URL.
* JSON only, explicit series id and observation date range, pagination via ``offset``/``limit``.
* ``"."`` (FRED's missing-value marker) decodes to ``None``, never zero.
* Units/frequency/title come from the ``/fred/series`` response and are verified, not hardcoded.
* HTTP 429, 5xx, connection errors and broken replies are retried a bounded number of times
  (``Retry-After`` replaces our own backoff, capped) and within a time limit, which the calls of
  one sync share (:meth:`FredClient.shared_time_limit`). Everything else fails at once.
* A response over :data:`MAX_BODY_BYTES` is refused while it is being read.
"""

from __future__ import annotations

import json
import logging
import math
import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from types import TracebackType
from typing import Any, Final, Self
from urllib.parse import urlsplit

import httpx2
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from app.core.config import Settings
from app.core.errors import AppError
from app.core.http import (
    ResponseTooLargeError,
    UrlNotAllowedError,
    check_url,
    read_capped,
    retry_after_seconds,
)
from app.core.redaction import redact_text, redact_url
from app.core.retry import (
    CONNECTION_ERRORS,
    RetryableError,
    RetryPolicy,
    TimeLimit,
    call_with_retries,
)
from app.research.replay import replay_transport

logger = logging.getLogger("app.research.fred")

FRED_HOST: Final = "api.stlouisfed.org"
FRED_BASE_URL: Final = f"https://{FRED_HOST}/fred"
#: Initial series of the research view (blueprint 5.4). Metadata is fetched, never assumed.
INITIAL_SERIES: Final[tuple[str, ...]] = ("CPIAUCSL", "FEDFUNDS", "DGS10")
#: FRED series ids: upper-case letters, digits, ``_`` and ``.`` (we normalize to upper case).
SERIES_ID_RE: Final = re.compile(r"^[A-Z0-9][A-Z0-9_.]{0,63}$")
#: FRED's maximum page size for observations.
MAX_PAGE_LIMIT: Final = 100_000
#: Hard cap on pages per call (defensive: a misbehaving ``count`` must not loop forever).
MAX_PAGES: Final = 1_000
MISSING_VALUE: Final = "."
#: Same numbers as the defaults of the ``fred_*`` settings.
DEFAULT_RETRY: Final = RetryPolicy(
    max_attempts=3,
    backoff_seconds=2.0,
    backoff_multiplier=2.0,
    max_backoff_seconds=30.0,
    time_limit_seconds=75.0,
    accept_shorter_retry_after=True,
)
#: Decompressed size. A full page (100,000 observations of about 100 bytes) is near 10 MB.
MAX_BODY_BYTES: Final = 32 * 1024 * 1024
FRED_SERIES_PAGE: Final = "https://fred.stlouisfed.org/series/{series_id}"


class FredError(AppError):
    """A FRED call failed. ``message`` is fixed text chosen here: never the raw response."""

    code = "fred_error"
    status_code = 502
    message = "The FRED request failed."

    def __init__(self, message: str | None = None, *, retry_after: int | None = None) -> None:
        super().__init__(self.code, message or self.message, status_code=self.status_code)
        self.retry_after = retry_after


class FredDisabledError(FredError):
    code = "fred_disabled"
    status_code = 503
    message = "FRED integration is disabled: no API key is configured."


class FredAuthError(FredError):
    code = "fred_bad_api_key"
    status_code = 502
    message = "FRED rejected the configured API key."


class FredNotFoundError(FredError):
    code = "fred_series_not_found"
    status_code = 404
    message = "FRED has no series with that id."


class FredRequestError(FredError):
    code = "fred_bad_request"
    status_code = 502
    message = "FRED rejected the request parameters."


class FredRateLimitedError(FredError):
    code = "fred_rate_limited"
    status_code = 503
    message = "FRED rate limit reached; try again later."


class FredUnavailableError(FredError):
    code = "fred_unavailable"
    status_code = 502
    message = "FRED is unavailable."


class FredResponseError(FredError):
    code = "fred_invalid_response"
    status_code = 502
    message = "FRED returned an unexpected response."


@dataclass(frozen=True, slots=True)
class SeriesMetadata:
    series_id: str
    title: str
    units: str
    units_short: str | None
    frequency: str
    frequency_short: str | None
    seasonal_adjustment: str | None
    notes: str | None
    last_updated: datetime | None
    observation_start: date | None
    observation_end: date | None
    realtime_start: date | None
    realtime_end: date | None

    @property
    def source_uri(self) -> str:
        return FRED_SERIES_PAGE.format(series_id=self.series_id)


@dataclass(frozen=True, slots=True)
class Observation:
    observation_date: date
    realtime_start: date
    realtime_end: date
    value: Decimal | None  # None = FRED "." (missing), never zero


# --- response payloads (only the fields we use; extra ignored) ---


class _SeriesItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    title: str = Field(min_length=1)
    units: str = Field(min_length=1)
    units_short: str | None = None
    frequency: str = Field(min_length=1)
    frequency_short: str | None = None
    seasonal_adjustment: str | None = None
    notes: str | None = None
    last_updated: str | None = None
    observation_start: date | None = None
    observation_end: date | None = None
    realtime_start: date | None = None
    realtime_end: date | None = None


class _SeriesPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    seriess: list[_SeriesItem]


class _ObservationItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    observation_date: date = Field(alias="date")
    realtime_start: date
    realtime_end: date
    value: str


class _ObservationsPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    count: int = Field(ge=0)
    offset: int = Field(ge=0)
    limit: int = Field(ge=1)
    observations: list[_ObservationItem]


def normalize_series_id(series_id: str) -> str:
    """Upper-case and validate a FRED series id (raises ``ValueError`` if malformed)."""
    normalized = series_id.strip().upper()
    if not SERIES_ID_RE.fullmatch(normalized):
        raise ValueError("invalid_series_id")
    return normalized


def decode_value(raw: str) -> Decimal | None:
    """FRED observation value: ``"."`` (or empty) is missing -> ``None``; otherwise exact."""
    text = raw.strip()
    if text in ("", MISSING_VALUE):
        return None
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise FredResponseError() from None
    if not value.is_finite():
        raise FredResponseError()
    return value


def _parse_last_updated(raw: str | None) -> datetime | None:
    # FRED format: "2024-01-11 07:43:01-06".
    if not raw:
        return None
    text = raw.strip()
    if re.search(r"[+-]\d{2}$", text):  # "-06" -> "-0600" for %z
        text += "00"
    if not re.search(r"[+-]\d{4}$", text):  # no offset: timezone unknown, do not guess
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%d %H:%M:%S%z")
    except ValueError:
        return None


def validate_base_url(base_url: str) -> str:
    try:
        check_url(base_url, {FRED_HOST})
    except UrlNotAllowedError:
        raise ValueError("fred_host_not_allowed") from None
    parts = urlsplit(base_url)
    if parts.query or parts.fragment:
        raise ValueError("fred_host_not_allowed")
    return base_url.rstrip("/")


@dataclass(frozen=True, slots=True)
class _Reply:
    status: int
    retry_after: float | None
    body: bytes


class _FredRetryableError(RetryableError):
    """Carries the error to raise when no attempt is left."""

    def __init__(
        self,
        safe_url: str,
        error: FredError,
        *,
        status: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(safe_url, status=status, retry_after=retry_after)
        self.error = error


class FredClient:
    """Synchronous FRED client. Use as a context manager (closes its own ``httpx2.Client``)."""

    def __init__(
        self,
        api_key: SecretStr | str | None,
        *,
        base_url: str = FRED_BASE_URL,
        http: httpx2.Client | None = None,
        timeout: float = 15.0,
        page_limit: int = MAX_PAGE_LIMIT,
        retry: RetryPolicy = DEFAULT_RETRY,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        key = api_key.get_secret_value() if isinstance(api_key, SecretStr) else api_key
        if not key or not key.strip():
            raise FredDisabledError()
        if not 1 <= page_limit <= MAX_PAGE_LIMIT:
            raise ValueError("page_limit out of range")
        self._key = key.strip()
        self._base_url = validate_base_url(base_url)
        self._page_limit = page_limit
        self._timeout = timeout
        self._retry = retry
        self._sleep = sleep
        self._clock = clock
        self._shared_limit: TimeLimit | None = None
        self._owns_http = http is None
        self._http = http or httpx2.Client(timeout=timeout)
        self._http.follow_redirects = False

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def redact(self, text: str) -> str:
        """Mask the API key (as a query parameter or a literal) in ``text``."""
        return redact_text(redact_url(text), {self._key})

    @contextmanager
    def shared_time_limit(self) -> Iterator[None]:
        """The requests made inside share one time limit for retries, instead of one each."""
        self._shared_limit = TimeLimit(self._retry.time_limit_seconds, self._clock)
        try:
            yield
        finally:
            self._shared_limit = None

    # --- public API ---

    def get_series(self, series_id: str) -> SeriesMetadata:
        sid = normalize_series_id(series_id)
        payload = self._get_json("series", {"series_id": sid})
        try:
            parsed = _SeriesPayload.model_validate(payload)
        except ValidationError:
            raise FredResponseError() from None
        if len(parsed.seriess) != 1 or parsed.seriess[0].id.upper() != sid:
            raise FredResponseError("FRED returned metadata for a different series.")
        item = parsed.seriess[0]
        return SeriesMetadata(
            series_id=sid,
            title=item.title,
            units=item.units,
            units_short=item.units_short,
            frequency=item.frequency,
            frequency_short=item.frequency_short,
            seasonal_adjustment=item.seasonal_adjustment,
            notes=item.notes,
            last_updated=_parse_last_updated(item.last_updated),
            observation_start=item.observation_start,
            observation_end=item.observation_end,
            realtime_start=item.realtime_start,
            realtime_end=item.realtime_end,
        )

    def get_observations(
        self,
        series_id: str,
        start: date,
        end: date,
        *,
        realtime_start: date | None = None,
        realtime_end: date | None = None,
    ) -> list[Observation]:
        """All observations in ``[start, end]``, following pagination.

        Without vintage parameters FRED returns the current values (real-time period = today).
        With ``realtime_start``/``realtime_end`` it returns every vintage valid in that window
        (ALFRED-style point-in-time data).
        """
        sid = normalize_series_id(series_id)
        if start > end:
            raise ValueError("start after end")
        if (realtime_start is None) != (realtime_end is None):
            raise ValueError("realtime_start and realtime_end go together")
        if realtime_start and realtime_end and realtime_start > realtime_end:
            raise ValueError("realtime_start after realtime_end")
        params: dict[str, str | int] = {
            "series_id": sid,
            "observation_start": start.isoformat(),
            "observation_end": end.isoformat(),
            "sort_order": "asc",
            "limit": self._page_limit,
        }
        if realtime_start and realtime_end:
            params["realtime_start"] = realtime_start.isoformat()
            params["realtime_end"] = realtime_end.isoformat()

        out: list[Observation] = []
        offset = 0
        for _ in range(MAX_PAGES):
            payload = self._get_json("series/observations", {**params, "offset": offset})
            try:
                page = _ObservationsPayload.model_validate(payload)
            except ValidationError:
                raise FredResponseError() from None
            for item in page.observations:
                if item.realtime_end < item.realtime_start:
                    raise FredResponseError()
                out.append(
                    Observation(
                        observation_date=item.observation_date,
                        realtime_start=item.realtime_start,
                        realtime_end=item.realtime_end,
                        value=decode_value(item.value),
                    )
                )
            offset += len(page.observations)
            if not page.observations or offset >= page.count:
                return out
        raise FredResponseError("FRED pagination did not terminate.")

    # --- transport ---

    def _get_json(self, path: str, params: dict[str, str | int]) -> Any:
        limit = self._shared_limit or TimeLimit(self._retry.time_limit_seconds, self._clock)
        query = {**params, "api_key": self._key, "file_type": "json"}
        url = f"{self._base_url}/{path}"
        failure: FredError | None = None
        try:
            reply = call_with_retries(
                lambda number: self._send(url, query, limit.request_timeout(number, self._timeout)),
                policy=self._retry,
                limit=limit,
                sleep=self._sleep,
                logger=logger,
                event="fred_retry",
            )
        except _FredRetryableError as exc:
            failure = exc.error
        if failure is not None:  # raised here, so that no other exception is attached to it
            raise failure from None
        if reply.status != 200:
            raise self._error_for(reply)
        try:
            return json.loads(reply.body)
        except ValueError:
            raise FredResponseError() from None

    def _send(self, url: str, query: dict[str, str | int], timeout: float) -> _Reply:
        """One request; :class:`_FredRetryableError` when it may be tried again."""
        request = self._http.build_request("GET", url, params=query, timeout=timeout)
        try:
            check_url(str(request.url), {FRED_HOST})
        except UrlNotAllowedError:
            raise FredRequestError("FRED host is not allowlisted.") from None
        safe_url = self.redact(str(request.url))
        response: httpx2.Response | None = None
        body = b""
        error: FredError | None = None
        lost = False
        try:
            response = self._http.send(request, stream=True, follow_redirects=False)
            try:
                body = read_capped(response, MAX_BODY_BYTES)
            finally:
                response.close()
        except ResponseTooLargeError:
            logger.warning("fred_response_too_large", extra={"url": safe_url})
            error = FredResponseError("The FRED response is too large.")
        except httpx2.HTTPError as exc:
            logger.warning(
                "fred_request_failed", extra={"url": safe_url, "exc_type": type(exc).__name__}
            )
            error = FredUnavailableError()
            lost = isinstance(exc, CONNECTION_ERRORS)
        # Raised outside the ``except`` blocks: the httpx2 error, which quotes the URL, must not
        # stay attached as context.
        if error is not None and (response is None or response.status_code == 200):
            if lost:
                raise _FredRetryableError(safe_url, error)
            raise error
        assert response is not None  # noqa: S101 - without a response there is an error
        # An error reply without a readable body goes on: its status says enough.
        status = response.status_code
        logger.info("fred_request", extra={"url": safe_url, "status": status})
        reply = _Reply(status, retry_after_seconds(response), body)
        if status == 429 or status >= 500:
            raise _FredRetryableError(
                safe_url, self._error_for(reply), status=status, retry_after=reply.retry_after
            )
        return reply

    @staticmethod
    def _error_for(reply: _Reply) -> FredError:
        status = reply.status
        message = ""
        try:
            body = json.loads(reply.body)
            if isinstance(body, dict):
                message = str(body.get("error_message", ""))
        except ValueError:
            pass
        lowered = message.lower()
        if status == 429:
            hinted = reply.retry_after
            return FredRateLimitedError(retry_after=None if hinted is None else math.ceil(hinted))
        if status in (401, 403) or "api_key" in lowered or "api key" in lowered:
            return FredAuthError()
        if status == 404 or "does not exist" in lowered:
            return FredNotFoundError()
        if status >= 500:
            return FredUnavailableError()
        if status == 400:
            return FredRequestError()
        if 300 <= status < 400:
            return FredRequestError("FRED redirected the request; redirects are not followed.")
        return FredUnavailableError()


@contextmanager
def build_fred_client(settings: Settings) -> Iterator[FredClient]:
    """The configured client, on the offline replay when set. Raises :class:`FredDisabledError`
    without an API key."""
    retry = RetryPolicy(
        max_attempts=settings.fred_max_attempts,
        backoff_seconds=settings.fred_backoff_seconds,
        backoff_multiplier=settings.fred_backoff_multiplier,
        max_backoff_seconds=settings.fred_backoff_max_seconds,
        time_limit_seconds=settings.fred_retry_time_limit_seconds,
        accept_shorter_retry_after=True,
    )
    if settings.fred_api_key is None:
        raise FredDisabledError
    transport = replay_transport(settings.public_replay_dir)
    http = httpx2.Client(transport=transport, timeout=15.0) if transport is not None else None
    try:
        with FredClient(settings.fred_api_key, http=http, retry=retry) as client:
            yield client
    finally:
        if http is not None:
            http.close()
