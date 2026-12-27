"""EDGAR HTTP client: User-Agent, egress allowlist, redirects, rate limit, backoff, caching.

All HTTP is mocked with respx (no network). Bodies are synthetic SEC-shaped fixtures.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import httpx2
import pytest
import respx

from app.core.http import RateLimiter
from app.research.edgar.cache import MemoryResponseCache
from app.research.edgar.cik import companyfacts_url, submissions_url
from app.research.edgar.client import (
    EdgarClient,
    EdgarConfigError,
    EdgarHostError,
    EdgarHttpError,
    EdgarNotFoundError,
    EdgarRedirectError,
    EdgarUnavailableError,
    validate_user_agent,
)
from app.research.edgar.ratelimit import shared_sec_limiter
from tests.support.sec_fixtures import WIDGETS_CIK, load

UA = "Synthetic Research Test test-owner@example.com"
SUB_URL = submissions_url(WIDGETS_CIK)
SUB_BODY = load(f"submissions_CIK{WIDGETS_CIK}.json")


class FakeTime:
    """Monotonic clock + sleep that only advances virtual time (records every sleep)."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []
        self.wall = datetime(2026, 12, 1, tzinfo=UTC)

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(round(seconds, 6))
        self.now += seconds

    def utc(self) -> datetime:
        return self.wall


@pytest.fixture
def fake() -> FakeTime:
    return FakeTime()


def _client(
    fake: FakeTime,
    cache: MemoryResponseCache | None = None,
    *,
    ttl: timedelta = timedelta(0),
    rate: float = 2.0,
) -> EdgarClient:
    return EdgarClient(
        user_agent=UA,
        cache=cache or MemoryResponseCache(),
        limiter=RateLimiter(rate, clock=fake.monotonic, sleep=fake.sleep),
        cache_ttl=ttl,
        clock=fake.utc,
    )


@pytest.mark.parametrize(
    "value", [None, "", "   ", "python-httpx2/2.18", "test@example.com", "Bot\nx a@b.co"]
)
def test_user_agent_is_required_and_descriptive(value: str | None) -> None:
    with pytest.raises(EdgarConfigError):
        validate_user_agent(value)
    with pytest.raises(EdgarConfigError):
        EdgarClient(user_agent=value, cache=MemoryResponseCache(), limiter=RateLimiter(2))


def test_user_agent_is_sent(fake: FakeTime) -> None:
    with respx.mock(assert_all_called=True) as mock:
        route = mock.get(SUB_URL).respond(200, content=SUB_BODY)
        with _client(fake) as client:
            client.get(SUB_URL)
    assert route.calls.last.request.headers["User-Agent"] == UA


@pytest.mark.parametrize(
    "url",
    [
        "http://data.sec.gov/submissions/CIK0000990001.json",
        "https://evil.example/submissions/CIK0000990001.json",
        "https://data.sec.gov.evil.example/x.json",
        "https://user:pw@data.sec.gov/x.json",
        "https://data.sec.gov:8443/x.json",
        "https://efts.sec.gov/LATEST/search-index",
    ],
)
def test_only_allowlisted_https_hosts(fake: FakeTime, url: str) -> None:
    with respx.mock(assert_all_called=False) as mock, _client(fake) as client:
        with pytest.raises(EdgarHostError):
            client.get(url)
        assert not mock.calls


def test_off_host_redirect_is_rejected(fake: FakeTime) -> None:
    with respx.mock(assert_all_called=False) as mock, _client(fake) as client:
        mock.get(SUB_URL).respond(302, headers={"Location": "https://evil.example/steal"})
        evil = mock.get("https://evil.example/steal").respond(200, content=b"{}")
        with pytest.raises(EdgarRedirectError):
            client.get(SUB_URL)
        assert not evil.called


def test_on_host_redirect_is_followed(fake: FakeTime) -> None:
    moved = "https://www.sec.gov/moved/CIK0000990001.json"
    with respx.mock() as mock, _client(fake) as client:
        mock.get(SUB_URL).respond(301, headers={"Location": moved})
        mock.get(moved).respond(200, content=SUB_BODY)
        result = client.get(SUB_URL)
    assert result.body == SUB_BODY and result.url == SUB_URL


def test_404_raises_not_found(fake: FakeTime) -> None:
    with respx.mock() as mock, _client(fake) as client:
        mock.get(SUB_URL).respond(404)
        with pytest.raises(EdgarNotFoundError):
            client.get(SUB_URL)


def test_rate_limiter_spaces_requests_at_two_per_second(fake: FakeTime) -> None:
    with respx.mock() as mock, _client(fake) as client:
        mock.get(SUB_URL).respond(200, content=SUB_BODY)
        for _ in range(4):
            client.get(SUB_URL)
    assert fake.sleeps == [0.5, 0.5, 0.5]
    assert fake.now == pytest.approx(1001.5)


def test_rate_limiter_is_shared_across_clients(fake: FakeTime) -> None:
    limiter = RateLimiter(2.0, clock=fake.monotonic, sleep=fake.sleep)
    a = EdgarClient(
        user_agent=UA, cache=MemoryResponseCache(), limiter=limiter, cache_ttl=timedelta(0)
    )
    b = EdgarClient(
        user_agent=UA, cache=MemoryResponseCache(), limiter=limiter, cache_ttl=timedelta(0)
    )
    with respx.mock() as mock:
        mock.get(SUB_URL).respond(200, content=SUB_BODY)
        a.get(SUB_URL)
        b.get(SUB_URL)
    assert fake.sleeps == [0.5]
    assert shared_sec_limiter(2.0) is shared_sec_limiter(2.0)
    assert shared_sec_limiter(2.0).interval == 0.5


def test_429_backs_off_with_retry_after_then_succeeds(fake: FakeTime) -> None:
    with respx.mock() as mock, _client(fake) as client:
        route = mock.get(SUB_URL)
        route.side_effect = [
            httpx2.Response(429, headers={"Retry-After": "7"}),
            httpx2.Response(503),
            httpx2.Response(200, content=SUB_BODY),
        ]
        result = client.get(SUB_URL)
    assert result.origin == "network"
    assert route.call_count == 3
    # Retry-After (7s) beats the 1s exponential step; then 2s backoff for the 503.
    assert fake.sleeps == [7.0, 2.0]


def test_retries_are_bounded(fake: FakeTime) -> None:
    with respx.mock() as mock, _client(fake) as client:
        route = mock.get(SUB_URL).respond(429)
        with pytest.raises(EdgarUnavailableError):
            client.get(SUB_URL)
    assert route.call_count == 4
    assert fake.sleeps == [1.0, 2.0, 4.0]


def test_transport_errors_are_retried(fake: FakeTime) -> None:
    with respx.mock() as mock, _client(fake) as client:
        route = mock.get(SUB_URL)
        route.side_effect = [httpx2.ConnectError("down"), httpx2.Response(200, content=SUB_BODY)]
        assert client.get(SUB_URL).body == SUB_BODY
    assert fake.sleeps == [1.0]


def test_oversized_body_is_rejected_while_streaming(
    fake: FakeTime, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.research.edgar.client.MAX_BODY_BYTES", 1000)
    pulled: list[int] = []

    def chunks() -> Iterator[bytes]:
        for _ in range(100):  # 100 kB on offer; the client must stop after ~1 kB
            pulled.append(1)
            yield b"x" * 1000

    cache = MemoryResponseCache()
    with respx.mock() as mock, _client(fake, cache) as client:
        mock.get(SUB_URL).mock(return_value=httpx2.Response(200, content=chunks()))
        with pytest.raises(EdgarHttpError) as excinfo:
            client.get(SUB_URL)
    assert excinfo.value.status_code == 413
    assert len(pulled) <= 2
    assert cache.get(SUB_URL) is None


def test_body_broken_mid_read_is_retried(fake: FakeTime) -> None:
    def broken() -> Iterator[bytes]:
        yield b"{"
        raise httpx2.ReadError("connection reset")

    with respx.mock() as mock, _client(fake) as client:
        route = mock.get(SUB_URL)
        route.side_effect = [
            httpx2.Response(200, content=broken()),
            httpx2.Response(200, content=SUB_BODY),
        ]
        assert client.get(SUB_URL).body == SUB_BODY
    assert route.call_count == 2


def test_conditional_request_304_serves_cached_body(fake: FakeTime) -> None:
    cache = MemoryResponseCache()
    with respx.mock() as mock, _client(fake, cache) as client:
        route = mock.get(SUB_URL)
        route.side_effect = [
            httpx2.Response(
                200,
                content=SUB_BODY,
                headers={"ETag": '"v1"', "Last-Modified": "Mon, 01 Dec 2026 00:00:00 GMT"},
            ),
            httpx2.Response(304),
        ]
        first = client.get(SUB_URL)
        fake.wall += timedelta(hours=2)
        second = client.get(SUB_URL)
    assert first.origin == "network" and second.origin == "not_modified"
    conditional = route.calls[1].request.headers
    assert conditional["If-None-Match"] == '"v1"'
    assert conditional["If-Modified-Since"] == "Mon, 01 Dec 2026 00:00:00 GMT"
    assert second.body == SUB_BODY
    assert second.content_sha256 == first.content_sha256
    # Provenance: original download time kept, validation time moves forward.
    assert second.fetched_at == first.fetched_at
    assert second.validated_at == first.fetched_at + timedelta(hours=2)
    cached = cache.get(SUB_URL)
    assert cached is not None and cached.validated_at == second.validated_at


def test_fresh_cache_entry_is_served_without_a_request(fake: FakeTime) -> None:
    cache = MemoryResponseCache()
    with respx.mock() as mock, _client(fake, cache, ttl=timedelta(hours=1)) as client:
        route = mock.get(SUB_URL).respond(200, content=SUB_BODY, headers={"ETag": '"v1"'})
        client.get(SUB_URL)
        fake.wall += timedelta(minutes=30)
        hit = client.get(SUB_URL)
        fake.wall += timedelta(minutes=31)
        client.get(SUB_URL)
    assert hit.origin == "cache"
    assert route.call_count == 2


def test_changed_source_replaces_cache_with_new_hash(fake: FakeTime) -> None:
    cache = MemoryResponseCache()
    url = companyfacts_url(WIDGETS_CIK)
    with respx.mock() as mock, _client(fake, cache) as client:
        route = mock.get(url)
        route.side_effect = [
            httpx2.Response(200, content=b'{"v": 1}', headers={"ETag": '"a"'}),
            httpx2.Response(200, content=b'{"v": 2}', headers={"ETag": '"b"'}),
        ]
        a = client.get(url)
        b = client.get(url)
    assert a.content_sha256 != b.content_sha256
    assert b.json() == {"v": 2}
    cached = cache.get(url)
    assert cached is not None and cached.etag == '"b"'


def test_json_numbers_decode_as_decimal(fake: FakeTime) -> None:
    from decimal import Decimal

    with respx.mock() as mock, _client(fake) as client:
        mock.get(SUB_URL).respond(200, content=b'{"val": 0.1, "n": 3}')
        doc, _ = client.get_json(SUB_URL)
    assert doc["val"] == Decimal("0.1") and isinstance(doc["val"], Decimal)
