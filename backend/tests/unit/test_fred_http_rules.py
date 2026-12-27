"""The outbound HTTP rules of the FRED client, pinned (issue #60). Synthetic, no network.

Redirects, retries, exact delays and the API key staying out of errors and logs. The same tests
ran against the hand-written loop and the shared ``app.core.http`` rules.
"""

from __future__ import annotations

import logging
import traceback
from collections.abc import Iterator

import httpx2
import pytest
import respx

from app.research.fred.client import (
    MAX_BODY_BYTES,
    MAX_PAGE_LIMIT,
    FredClient,
    FredError,
    FredRateLimitedError,
    FredRequestError,
    FredResponseError,
    FredUnavailableError,
)
from tests.support.fred_fixtures import FAKE_KEY, FRED, series_payload

URL = f"{FRED}/series"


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
        FredClient(FAKE_KEY, sleep=sleeps.append, max_retries=6).get_series("DGS10")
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


@respx.mock
@pytest.mark.parametrize(
    "error",
    [httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.ReadError, httpx2.DecodingError],
)
def test_connection_errors_are_not_retried(
    client: FredClient, sleeps: list[float], error: type[httpx2.RequestError]
) -> None:
    """Today's behaviour, not a decision: issue #60 leaves open whether FRED should retry these."""
    route = respx.get(URL).mock(side_effect=error("synthetic"))
    with pytest.raises(FredUnavailableError):
        client.get_series("DGS10")
    assert route.call_count == 1 and sleeps == []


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
