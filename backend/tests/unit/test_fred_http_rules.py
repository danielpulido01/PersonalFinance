"""The outbound HTTP rules of the FRED client, pinned (issue #60). Synthetic, no network.

Redirects, retries, exact delays, the time limit and the API key staying out of errors and logs.
Time is simulated: no test waits.
"""

from __future__ import annotations

import logging
import re
import traceback
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import date
from pathlib import Path

import httpx2
import pytest
import respx

from app.api.research_deps import get_fred_client
from app.main import create_app
from app.research.fred.client import (
    DEFAULT_RETRY,
    MAX_BODY_BYTES,
    MAX_PAGE_LIMIT,
    FredAuthError,
    FredClient,
    FredError,
    FredRateLimitedError,
    FredRequestError,
    FredResponseError,
    FredUnavailableError,
)
from app.research.fred.service import fetch_series
from tests.support.api import client_for, login_as, make_settings
from tests.support.fred_fixtures import (
    FAKE_KEY,
    FRED,
    bad_key_response,
    observations_payload,
    series_payload,
)

URL = f"{FRED}/series"
OBSERVATIONS = f"{FRED}/series/observations"
NGINX_CONF = Path(__file__).resolve().parents[3] / "frontend" / "nginx.conf"


@pytest.fixture
def sleeps() -> list[float]:
    return []


@pytest.fixture
def client(sleeps: list[float]) -> FredClient:
    return FredClient(FAKE_KEY, sleep=sleeps.append)


def _ok() -> httpx2.Response:
    return httpx2.Response(200, json=series_payload("DGS10"))


@respx.mock
@pytest.mark.parametrize("status", [429, 500, 501, 503, 599])
def test_retried_statuses_and_exact_backoff(
    client: FredClient, sleeps: list[float], status: int
) -> None:
    route = respx.get(URL).respond(status)
    with pytest.raises(FredRateLimitedError if status == 429 else FredUnavailableError):
        client.get_series("DGS10")
    assert route.call_count == 3
    assert sleeps == [2.0, 4.0]


@respx.mock
def test_backoff_is_capped(sleeps: list[float]) -> None:
    respx.get(URL).respond(503)
    with pytest.raises(FredUnavailableError):
        FredClient(
            FAKE_KEY, sleep=sleeps.append, retry=replace(DEFAULT_RETRY, max_attempts=7)
        ).get_series("DGS10")
    assert sleeps == [2.0, 4.0, 8.0, 16.0, 30.0, 30.0]


@respx.mock
@pytest.mark.parametrize(
    ("retry_after", "delay"),
    [
        ("7", 7.0),
        ("1", 1.0),  # used instead of the 2 s backoff, even though it is shorter
        ("0", 0.0),
        ("600", 30.0),  # capped
        ("-5", 2.0),
        ("Wed, 21 Oct 2026 07:28:00 GMT", 2.0),  # date form: not supported
    ],
)
def test_retry_after_replaces_the_backoff(
    client: FredClient, sleeps: list[float], retry_after: str, delay: float
) -> None:
    limited = httpx2.Response(429, headers={"Retry-After": retry_after})
    respx.get(URL).mock(side_effect=[limited, _ok()])
    client.get_series("DGS10")
    assert sleeps == [delay]


@respx.mock
@pytest.mark.parametrize("status", [400, 401, 403, 404, 418])
def test_other_statuses_are_not_retried(
    client: FredClient, sleeps: list[float], status: int
) -> None:
    route = respx.get(URL).respond(status)
    with pytest.raises(FredError):
        client.get_series("DGS10")
    assert route.call_count == 1 and sleeps == []


LOST = [httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.ReadError, httpx2.DecodingError]


@respx.mock
@pytest.mark.parametrize("error", LOST)
def test_success_after_one_connection_error(
    client: FredClient, sleeps: list[float], error: type[httpx2.RequestError]
) -> None:
    route = respx.get(URL).mock(side_effect=[error("synthetic"), _ok()])
    assert client.get_series("DGS10").series_id == "DGS10"
    assert route.call_count == 2 and sleeps == [2.0]


@respx.mock
@pytest.mark.parametrize("error", LOST)
def test_connection_errors_give_up_after_the_last_attempt(
    client: FredClient, sleeps: list[float], error: type[httpx2.RequestError]
) -> None:
    route = respx.get(URL).mock(side_effect=error("synthetic"))
    with pytest.raises(FredUnavailableError):
        client.get_series("DGS10")
    assert route.call_count == 3 and sleeps == [2.0, 4.0]


def _broken() -> Iterator[bytes]:
    yield b"{"
    raise httpx2.ReadError("synthetic")


@respx.mock
def test_a_body_that_breaks_off_is_retried(client: FredClient, sleeps: list[float]) -> None:
    respx.get(URL).mock(side_effect=[httpx2.Response(200, content=_broken()), _ok()])
    assert client.get_series("DGS10").series_id == "DGS10"
    assert sleeps == [2.0]


@respx.mock
@pytest.mark.parametrize(
    ("reply", "error"),
    [
        (bad_key_response, FredAuthError),
        (lambda: httpx2.Response(401), FredAuthError),
        (lambda: httpx2.Response(403, content=_broken()), FredAuthError),
    ],
)
def test_a_rejected_key_fails_at_once(
    client: FredClient,
    sleeps: list[float],
    reply: Callable[[], httpx2.Response],
    error: type[FredError],
) -> None:
    route = respx.get(URL).mock(return_value=reply())
    with pytest.raises(error):
        client.get_series("DGS10")
    assert route.call_count == 1 and sleeps == []


@respx.mock
def test_a_host_that_is_not_allowed_fails_at_once(
    client: FredClient, sleeps: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client, "_base_url", "https://evil.example/fred")
    with pytest.raises(FredRequestError):
        client.get_series("DGS10")
    assert not respx.calls and sleeps == []


# --- time limit


class FakeTime:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def unreachable(self, request: httpx2.Request) -> httpx2.Response:
        """No answer: the client waits for its whole timeout."""
        self.now += request.extensions["timeout"]["connect"]
        raise httpx2.ConnectTimeout(f"synthetic failure for {request.url}", request=request)

    def slow(self, seconds: float, response: httpx2.Response) -> httpx2.Response:
        self.now += seconds
        return response


@pytest.fixture
def fake() -> FakeTime:
    return FakeTime()


def _timed(fake: FakeTime) -> FredClient:
    return FredClient(FAKE_KEY, sleep=fake.sleep, clock=fake.clock)


@respx.mock
def test_retry_after_cannot_push_a_call_past_the_time_limit(fake: FakeTime) -> None:
    client = FredClient(
        FAKE_KEY,
        sleep=fake.sleep,
        clock=fake.clock,
        retry=replace(DEFAULT_RETRY, max_attempts=10),
    )
    route = respx.get(URL).respond(429, headers={"Retry-After": "30"})
    with pytest.raises(FredRateLimitedError) as info:
        client.get_series("DGS10")
    # A third wait would end after 90 s: it fails now instead of waiting or asking too early.
    assert fake.sleeps == [30.0, 30.0] and route.call_count == 3
    assert info.value.retry_after == 30


def _web_server_limit() -> int:
    found = re.search(r"proxy_read_timeout (\d+)s;", NGINX_CONF.read_text(encoding="utf-8"))
    assert found
    return int(found[1])


def _sync(client: FredClient) -> tuple[int, str]:
    """The sync endpoint, without a database: a failed sync never gets that far."""
    app = create_app(make_settings(fred_api_key=FAKE_KEY))
    login_as(app)
    app.dependency_overrides[get_fred_client] = lambda: client
    with client_for(app) as api:
        response = api.post(
            "/api/v1/research/macro/DGS10/sync", json={"start": "2024-01-01", "end": "2024-12-31"}
        )
    return response.status_code, response.json()["code"]


@respx.mock
def test_sync_against_an_unreachable_fred_ends_with_our_own_error(fake: FakeTime) -> None:
    series = respx.get(URL).mock(side_effect=fake.unreachable)
    observations = respx.get(OBSERVATIONS)
    assert _sync(_timed(fake)) == (502, "fred_unavailable")
    assert series.call_count == 3 and not observations.called  # the first failure ends the sync
    assert fake.now - 1000 == 15 + 2 + 15 + 4 + 15


@respx.mock
def test_the_calls_of_a_sync_share_the_time_limit(fake: FakeTime) -> None:
    """The first call only succeeds on its last attempt; then FRED is gone."""
    attempts = iter([fake.unreachable, fake.unreachable, lambda _r: fake.slow(14, _ok())])
    respx.get(URL).mock(side_effect=lambda request: next(attempts)(request))
    observations = respx.get(OBSERVATIONS).mock(side_effect=fake.unreachable)
    assert _sync(_timed(fake)) == (502, "fred_unavailable")
    # 50 s are gone. One full attempt, a wait, and a retry with only the 8 s that are left.
    assert [c.request.extensions["timeout"]["connect"] for c in observations.calls] == [15, 8]
    assert fake.now - 1000 == DEFAULT_RETRY.time_limit_seconds < _web_server_limit()


@respx.mock
def test_the_time_limit_does_not_stop_a_slow_sync_that_works(fake: FakeTime) -> None:
    respx.get(URL).mock(side_effect=lambda _r: fake.slow(80, _ok()))
    page = httpx2.Response(200, json=observations_payload([("2024-01-01", "1")]))
    route = respx.get(OBSERVATIONS).mock(return_value=page)
    _, rows = fetch_series(_timed(fake), "DGS10", date(2024, 1, 1), date(2024, 12, 31))
    assert len(rows) == 1
    assert route.calls.last.request.extensions["timeout"]["connect"] == 15


@respx.mock
def test_each_sync_gets_its_own_time_limit(fake: FakeTime) -> None:
    client = _timed(fake)
    respx.get(URL).mock(side_effect=fake.unreachable)
    for _ in range(2):
        fake.sleeps.clear()
        with pytest.raises(FredUnavailableError):
            fetch_series(client, "DGS10", date(2024, 1, 1), date(2024, 12, 31))
        assert fake.sleeps == [2.0, 4.0]


@respx.mock
@pytest.mark.parametrize("location", ["https://evil.example/x", f"{FRED}/moved", "/fred/moved"])
def test_every_redirect_is_refused(sleeps: list[float], location: str) -> None:
    route = respx.get(URL).respond(302, headers={"Location": location})
    with httpx2.Client(follow_redirects=True) as http:  # a caller's setting does not matter
        client = FredClient(FAKE_KEY, http=http, sleep=sleeps.append)
        with pytest.raises(FredRequestError):
            client.get_series("DGS10")
    assert route.call_count == 1 and len(respx.calls) == 1


def _leaky(request: httpx2.Request) -> httpx2.Response:
    raise httpx2.ConnectError(f"synthetic failure for {request.url}", request=request)


@respx.mock
@pytest.mark.parametrize(
    "reply",
    [
        _leaky,
        httpx2.Response(429),
        httpx2.Response(503),
        httpx2.Response(400, json={"error_message": f"bad api_key={FAKE_KEY}"}),
        httpx2.Response(200, content=f"not json {FAKE_KEY}".encode()),
        httpx2.Response(302, headers={"Location": f"https://evil.example/?api_key={FAKE_KEY}"}),
    ],
    ids=["transport", "429", "503", "400", "not-json", "redirect"],
)
def test_key_and_url_never_reach_errors_or_logs(
    client: FredClient, caplog: pytest.LogCaptureFixture, reply: object
) -> None:
    caplog.set_level(logging.DEBUG, logger="app")
    respx.get(URL).mock(side_effect=reply) if callable(reply) else respx.get(URL).mock(
        return_value=reply
    )
    with pytest.raises(FredError) as info:
        client.get_series("DGS10")
    exc = info.value
    printed = "".join(traceback.format_exception(exc))
    for text in (str(exc), repr(exc), exc.message, printed):
        assert FAKE_KEY not in text and URL not in text
    assert exc.__cause__ is None
    if reply is _leaky or getattr(reply, "status_code", None) in (429, 503):
        # Retried errors: nothing attached at all, not even as suppressed context.
        assert exc.__context__ is None and exc.__suppress_context__
        retries = [r for r in caplog.records if r.message == "fred_retry"]
        assert [r.__dict__["delay_s"] for r in retries] == [2.0, 4.0]
        assert all("api_key=[REDACTED]" in r.__dict__["url"] for r in retries)
    app_records = [r for r in caplog.records if r.name.startswith("app")]
    assert app_records
    assert all(FAKE_KEY not in f"{r.getMessage()} {r.__dict__}" for r in app_records)


# --- size limit (new with the shared rules)


def _endless(pulled: list[int]) -> Iterator[bytes]:
    for _ in range(100):
        pulled.append(1)
        yield b"x" * 1000


@respx.mock
def test_oversized_response_is_refused_while_reading(
    client: FredClient, sleeps: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.research.fred.client.MAX_BODY_BYTES", 2500)
    pulled: list[int] = []
    route = respx.get(URL).mock(return_value=httpx2.Response(200, content=_endless(pulled)))
    with pytest.raises(FredResponseError, match="fred_invalid_response") as info:
        client.get_series("DGS10")
    assert info.value.message == "The FRED response is too large."
    assert len(pulled) == 3
    assert route.call_count == 1 and sleeps == []


@respx.mock
def test_oversized_error_reply_keeps_the_meaning_of_its_status(
    client: FredClient, sleeps: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.research.fred.client.MAX_BODY_BYTES", 10)
    respx.get(URL).respond(503, content=b"x" * 11)
    with pytest.raises(FredUnavailableError):
        client.get_series("DGS10")
    assert sleeps == [2.0, 4.0]


def test_size_limit_leaves_room_for_a_full_page() -> None:
    row = (
        b'{"realtime_start":"2026-12-20","realtime_end":"2026-12-20",'
        b'"date":"2024-01-01","value":"123456789.123456"},'
    )
    assert len(row) * MAX_PAGE_LIMIT * 2 < MAX_BODY_BYTES
