"""The outbound HTTP rules of the SEC client, pinned (issue #60). Synthetic, no network.

Redirects, retries, exact delays, time and size limits. Everything goes through the public client.
"""

from __future__ import annotations

import gzip
import logging
from dataclasses import replace
from datetime import timedelta

import httpx2
import pytest
import respx

from app.core.http import RateLimiter
from app.research.edgar.cache import MemoryResponseCache
from app.research.edgar.client import (
    DEFAULT_RETRY,
    EdgarClient,
    EdgarHttpError,
    EdgarRedirectError,
    EdgarUnavailableError,
)

CONTACT = "test-owner@example.com"
UA = f"Synthetic Research Test {CONTACT}"
URL = "https://data.sec.gov/submissions/CIK0000990001.json"
HOP = "https://www.sec.gov/hop/{}"
BODY = b'{"name": "Synthetic Widgets"}'


class FakeTime:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(round(seconds, 6))
        self.now += seconds


@pytest.fixture
def fake() -> FakeTime:
    return FakeTime()


@pytest.fixture
def client(fake: FakeTime) -> EdgarClient:
    return EdgarClient(
        user_agent=UA,
        cache=MemoryResponseCache(),
        limiter=RateLimiter(2, clock=fake.clock, sleep=fake.sleep),
        cache_ttl=timedelta(0),
    )


def _redirect(to: str) -> httpx2.Response:
    return httpx2.Response(302, headers={"Location": to})


# --- redirects


@respx.mock
def test_three_redirects_are_followed_each_in_its_own_slot(
    client: EdgarClient, fake: FakeTime
) -> None:
    respx.get(URL).mock(return_value=_redirect(HOP.format(1)))
    respx.get(HOP.format(1)).mock(return_value=_redirect("/hop/2"))  # relative Location
    respx.get(HOP.format(2)).mock(return_value=_redirect(HOP.format(3)))
    respx.get(HOP.format(3)).respond(200, content=BODY)
    assert client.get(URL).body == BODY
    assert fake.sleeps == [0.5, 0.5, 0.5]  # rate limited, but no backoff


@respx.mock
def test_a_fourth_redirect_is_rejected(client: EdgarClient) -> None:
    respx.get(URL).mock(return_value=_redirect(HOP.format(1)))
    for n in (1, 2, 3):
        respx.get(HOP.format(n)).mock(return_value=_redirect(HOP.format(n + 1)))
    last = respx.get(HOP.format(4)).respond(200, content=BODY)
    with pytest.raises(EdgarRedirectError):
        client.get(URL)
    assert not last.called


@respx.mock
@pytest.mark.parametrize(
    "location",
    [
        None,
        "http://www.sec.gov/x",
        "https://evil.example/x",
        "https://user:pw@www.sec.gov/x",
        "https://www.sec.gov:8443/x",
        "//evil.example/x",
        "https://www.sec.gov:notaport/x",
        "https://[www.sec.gov/x",
    ],
)
def test_unsafe_redirect_is_rejected_without_a_retry(
    client: EdgarClient, fake: FakeTime, location: str | None
) -> None:
    headers = {} if location is None else {"Location": location}
    route = respx.get(URL).respond(302, headers=headers)
    with pytest.raises(EdgarRedirectError):
        client.get(URL)
    assert route.call_count == 1 and len(respx.calls) == 1
    assert fake.sleeps == []


@respx.mock
def test_a_redirect_is_not_an_attempt_and_retries_stay_on_its_target(
    client: EdgarClient, fake: FakeTime
) -> None:
    first = respx.get(URL).mock(return_value=_redirect(HOP.format(1)))
    target = respx.get(HOP.format(1)).respond(503)
    with pytest.raises(EdgarUnavailableError):
        client.get(URL)
    assert (first.call_count, target.call_count) == (1, 4)
    assert fake.sleeps == [0.5, 1.0, 2.0, 4.0]


@respx.mock
def test_redirects_are_counted_across_retries(client: EdgarClient) -> None:
    respx.get(URL).mock(side_effect=[httpx2.Response(503), _redirect(HOP.format(1))])
    respx.get(HOP.format(1)).mock(
        side_effect=[httpx2.Response(503), _redirect(HOP.format(2)), _redirect(HOP.format(2))]
    )
    respx.get(HOP.format(2)).mock(return_value=_redirect(HOP.format(1)))
    with pytest.raises(EdgarRedirectError):
        client.get(URL)
    assert len(respx.calls) == 6


# --- retries and delays


@respx.mock
@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
def test_retried_statuses(client: EdgarClient, fake: FakeTime, status: int) -> None:
    respx.get(URL).mock(side_effect=[httpx2.Response(status), httpx2.Response(200, content=BODY)])
    assert client.get(URL).body == BODY
    assert fake.sleeps == [1.0]


@respx.mock
@pytest.mark.parametrize("status", [400, 401, 403, 410, 501])
def test_other_statuses_are_not_retried(client: EdgarClient, status: int) -> None:
    route = respx.get(URL).respond(status)
    with pytest.raises(EdgarHttpError) as info:
        client.get(URL)
    assert info.value.status_code == status
    assert route.call_count == 1


@respx.mock
def test_connection_errors_are_retried_then_unavailable(
    client: EdgarClient, fake: FakeTime
) -> None:
    route = respx.get(URL).mock(side_effect=httpx2.ConnectTimeout("synthetic"))
    with pytest.raises(EdgarUnavailableError):
        client.get(URL)
    assert route.call_count == 4
    assert fake.sleeps == [1.0, 2.0, 4.0]


@respx.mock
@pytest.mark.parametrize(
    ("retry_after", "delay"),
    [
        ("7", 7.0),  # larger than the 1 s backoff
        ("0", 1.0),  # smaller: the backoff wins
        ("-5", 1.0),
        ("2.5", 2.5),
        ("600", 60.0),  # capped
        ("Wed, 21 Oct 2026 07:28:00 GMT", 1.0),  # date form: not supported
    ],
)
def test_delay_is_the_larger_of_backoff_and_retry_after(
    client: EdgarClient, fake: FakeTime, retry_after: str, delay: float
) -> None:
    respx.get(URL).mock(
        side_effect=[
            httpx2.Response(429, headers={"Retry-After": retry_after}),
            httpx2.Response(200, content=BODY),
        ]
    )
    client.get(URL)
    assert fake.sleeps == [delay]


# --- time limit


@respx.mock
def test_retry_after_cannot_push_a_call_past_the_time_limit(fake: FakeTime) -> None:
    limiter = RateLimiter(2, clock=fake.clock, sleep=fake.sleep)
    client = EdgarClient(
        user_agent=UA,
        cache=MemoryResponseCache(),
        limiter=limiter,
        retry=replace(DEFAULT_RETRY, time_limit_seconds=50),
        monotonic=fake.clock,
    )
    route = respx.get(URL).respond(429, headers={"Retry-After": "30"})
    with pytest.raises(EdgarUnavailableError):
        client.get(URL)
    assert route.call_count == 2 and fake.now == 1030
    # SEC asked for 30 s: this call gave up, but the next one still waits for them.
    limiter.acquire()
    assert fake.sleeps == [30.0, 30.0]


@respx.mock
def test_a_retry_held_back_past_the_limit_is_not_sent(fake: FakeTime) -> None:
    """Another caller's back-off is longer than the time this call has left."""
    limiter = RateLimiter(2, clock=fake.clock, sleep=fake.sleep)
    client = EdgarClient(
        user_agent=UA,
        cache=MemoryResponseCache(),
        limiter=limiter,
        retry=replace(DEFAULT_RETRY, time_limit_seconds=50),
        monotonic=fake.clock,
    )

    def fail(_request: httpx2.Request) -> httpx2.Response:
        limiter.penalize(60)
        return httpx2.Response(503)

    route = respx.get(URL).mock(side_effect=fail)
    with pytest.raises(EdgarUnavailableError):
        client.get(URL)
    assert route.call_count == 1


@respx.mock
def test_default_time_limit_leaves_room_for_the_longest_waits(fake: FakeTime) -> None:
    client = EdgarClient(
        user_agent=UA,
        cache=MemoryResponseCache(),
        limiter=RateLimiter(2, clock=fake.clock, sleep=fake.sleep),
        monotonic=fake.clock,
    )

    def slow(request: httpx2.Request) -> httpx2.Response:
        fake.now += 60  # connecting and reading each just within the 30 s timeout
        assert request.extensions["timeout"]["read"] == 30
        return httpx2.Response(503, headers={"Retry-After": "600"})

    route = respx.get(URL).mock(side_effect=slow)
    with pytest.raises(EdgarUnavailableError):
        client.get(URL)
    assert route.call_count == 4 and fake.sleeps == [60.0, 60.0, 60.0]


# --- size limit and logs


@respx.mock
def test_size_limit_counts_decompressed_bytes(
    client: EdgarClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.research.edgar.client.MAX_BODY_BYTES", 1000)
    packed = gzip.compress(b"x" * 1001)
    assert len(packed) < 1000
    route = respx.get(URL).respond(200, headers={"Content-Encoding": "gzip"}, content=packed)
    with pytest.raises(EdgarHttpError) as info:
        client.get(URL)
    assert info.value.status_code == 413
    assert route.call_count == 1  # not retried
    respx.get(URL).respond(200, content=b"x" * 1000)  # exactly the limit is fine
    assert len(client.get(URL).body) == 1000


@respx.mock
def test_contact_address_is_not_logged(
    client: EdgarClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    respx.get(URL).respond(503)
    with pytest.raises(EdgarUnavailableError) as info:
        client.get(URL)
    assert [r.__dict__["delay_s"] for r in caplog.records if r.message == "sec_retry"] == [1, 2, 4]
    assert CONTACT not in str(info.value)
    assert all(CONTACT not in f"{r.getMessage()} {r.__dict__}" for r in caplog.records)
