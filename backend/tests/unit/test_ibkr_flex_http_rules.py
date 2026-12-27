"""The outbound HTTP rules of the IBKR Flex client, pinned (issue #60). Synthetic, no network.

Pinned host, redirects, retries, exact delays, size limit, rate limit and the token staying out
of errors and logs. The same tests ran against the hand-written loop and ``app.core.http``.
"""

from __future__ import annotations

import logging
import traceback
from collections.abc import Iterator

import httpx2
import pytest
import respx

from app.ingestion.ibkr_flex_client import (
    PENDING_CODES,
    RATE_LIMIT_CODES,
    TRANSIENT_CODES,
    FlexAttemptsExhaustedError,
    FlexConfigError,
    FlexError,
    FlexPermanentError,
    FlexRateLimiter,
    FlexResponseError,
    IbkrFlexClient,
)
from tests.support.ibkr_flex_ws_fixtures import (
    BASE_URL,
    CREDENTIALS,
    FAKE_QUERY_ID,
    FAKE_TOKEN,
    HOSTS,
    REFERENCE_CODE,
    SEND_URL,
    error,
    send_success,
)


class FakeTime:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def fake() -> FakeTime:
    return FakeTime()


def _client(fake: FakeTime, *, max_attempts: int = 4, max_bytes: int = 5000) -> IbkrFlexClient:
    return IbkrFlexClient(
        CREDENTIALS,
        base_url=BASE_URL,
        allowed_hosts=HOSTS,
        max_attempts=max_attempts,
        max_bytes=max_bytes,
        limiter=FlexRateLimiter(clock=fake.clock, sleep=fake.sleep),
        sleep=fake.sleep,
    )


@pytest.fixture
def client(fake: FakeTime) -> Iterator[IbkrFlexClient]:
    with _client(fake) as c:
        yield c


# --- retries and delays


@respx.mock
def test_exact_backoff_and_no_wait_after_the_last_attempt(fake: FakeTime) -> None:
    route = respx.get(SEND_URL).respond(503)
    with _client(fake, max_attempts=8) as client, pytest.raises(FlexAttemptsExhaustedError):
        client.send_request()
    assert route.call_count == 8
    assert fake.sleeps == [2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0]


@respx.mock
@pytest.mark.parametrize("code", sorted(PENDING_CODES | RATE_LIMIT_CODES | TRANSIENT_CODES))
def test_try_again_codes_inside_a_200_are_retried(
    client: IbkrFlexClient, fake: FakeTime, code: str
) -> None:
    respx.get(SEND_URL).mock(
        side_effect=[
            httpx2.Response(200, content=error(code)),
            httpx2.Response(200, content=send_success()),
        ]
    )
    assert client.send_request() == REFERENCE_CODE
    assert fake.sleeps == [2.0]


@respx.mock
@pytest.mark.parametrize("status", [429, 503])
def test_retry_after_is_ignored(client: IbkrFlexClient, fake: FakeTime, status: int) -> None:
    respx.get(SEND_URL).mock(
        side_effect=[
            httpx2.Response(status, headers={"Retry-After": "45"}),
            httpx2.Response(200, content=send_success()),
        ]
    )
    client.send_request()
    assert fake.sleeps == [2.0]


@respx.mock
@pytest.mark.parametrize("fault", [httpx2.ConnectError, httpx2.ReadTimeout, httpx2.ReadError])
def test_connection_errors_are_retried(
    client: IbkrFlexClient, fake: FakeTime, fault: type[httpx2.TransportError]
) -> None:
    respx.get(SEND_URL).mock(
        side_effect=[fault("synthetic"), httpx2.Response(200, content=send_success())]
    )
    assert client.send_request() == REFERENCE_CODE
    assert fake.sleeps == [2.0]


@respx.mock
@pytest.mark.parametrize("code", ["1003", "1012", "1013", "1014", "1015", "1020", "9999"])
def test_permanent_codes_are_not_retried(client: IbkrFlexClient, fake: FakeTime, code: str) -> None:
    route = respx.get(SEND_URL).respond(200, content=error(code))
    with pytest.raises(FlexError) as info:
        client.send_request()
    assert info.value.ibkr_code == code and not info.value.retryable
    assert route.call_count == 1 and fake.sleeps == []


@respx.mock
@pytest.mark.parametrize("status", [201, 400, 401, 403, 404])
def test_other_statuses_are_not_retried(client: IbkrFlexClient, status: int) -> None:
    route = respx.get(SEND_URL).respond(status, content=send_success())
    with pytest.raises(FlexPermanentError) as info:
        client.send_request()
    assert info.value.code == "ibkr_flex_http_error"
    assert route.call_count == 1


# --- hosts and redirects


@respx.mock
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("location", ["https://evil.example/x", f"{BASE_URL}/Moved"])
def test_every_redirect_is_refused(client: IbkrFlexClient, status: int, location: str) -> None:
    route = respx.get(SEND_URL).respond(status, headers={"Location": location})
    with pytest.raises(FlexPermanentError) as info:
        client.send_request()
    assert info.value.code == "ibkr_flex_redirect_refused"
    assert route.call_count == 1 and len(respx.calls) == 1


@pytest.mark.parametrize(
    "url",
    [
        f"https://user:pw@{HOSTS[0]}/x",
        f"https://{HOSTS[0]}@evil.example/x",
        f"https://{HOSTS[0]}/x#fragment",
        f"https://{HOSTS[0]}:8443/x",  # new with the shared rules: default port only
        "",
    ],
)
def test_unsafe_base_url_is_refused(url: str) -> None:
    with pytest.raises(FlexConfigError):
        IbkrFlexClient(CREDENTIALS, base_url=url, allowed_hosts=HOSTS)


# --- size limit


@respx.mock
@pytest.mark.parametrize("declared", [True, False])
def test_size_limit_is_not_retried(client: IbkrFlexClient, declared: bool) -> None:
    pulled: list[int] = []

    def chunks() -> Iterator[bytes]:
        for _ in range(100):
            pulled.append(1)
            yield b"x" * 1000

    headers = {"Content-Length": "100000"} if declared else {}
    route = respx.get(SEND_URL).mock(
        side_effect=lambda _r: httpx2.Response(200, headers=headers, content=chunks())
    )
    with pytest.raises(FlexResponseError) as info:
        client.send_request()
    assert info.value.code == "ibkr_flex_response_too_large"
    assert route.call_count == 1
    assert len(pulled) == (0 if declared else 6)  # a declared size is refused before reading


# --- rate limit


def test_rate_limit_exact_waits(fake: FakeTime) -> None:
    limiter = FlexRateLimiter(clock=fake.clock, sleep=fake.sleep)
    for _ in range(13):
        limiter.acquire()
    # Ten requests a second apart, then the 11th waits for the first to leave the minute.
    assert fake.sleeps == [1.0] * 9 + [51.0, 1.0, 1.0]


# --- secrets


def _leaky(request: httpx2.Request) -> httpx2.Response:
    raise httpx2.ConnectError(f"synthetic failure for {request.url}", request=request)


@respx.mock
@pytest.mark.parametrize(
    "reply",
    [
        _leaky,
        lambda _r: httpx2.Response(503),
        lambda _r: httpx2.Response(403),
        lambda _r: httpx2.Response(302, headers={"Location": f"https://evil.example/{FAKE_TOKEN}"}),
        lambda _r: httpx2.Response(200, content=error("1015", f"bad token {FAKE_TOKEN}")),
        lambda _r: httpx2.Response(200, content=f"<not xml {FAKE_TOKEN}".encode()),
        lambda _r: httpx2.Response(200, content=b"x" * 6000),
    ],
    ids=["transport", "503", "403", "redirect", "code", "malformed", "too-large"],
)
def test_token_and_url_never_reach_errors_or_logs(
    client: IbkrFlexClient, caplog: pytest.LogCaptureFixture, reply: object
) -> None:
    caplog.set_level(logging.DEBUG)
    respx.get(SEND_URL).mock(side_effect=reply)
    with pytest.raises(FlexError) as info:
        client.send_request()
    exc = info.value
    printed = "".join(traceback.format_exception(exc))
    logged = "\n".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records)
    assert caplog.records
    for secret in (FAKE_TOKEN, FAKE_QUERY_ID):
        assert secret not in logged
        for text in (str(exc), repr(exc), printed):
            assert secret not in text and SEND_URL not in text
