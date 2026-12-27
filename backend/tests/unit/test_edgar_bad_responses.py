"""EDGAR client: unusable 200 responses (not JSON, corrupt compression). Synthetic, no network."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx

from app.research.edgar.cache import MemoryResponseCache
from app.research.edgar.cik import submissions_url
from app.research.edgar.client import EdgarClient, EdgarHttpError, EdgarUnavailableError
from app.research.edgar.ratelimit import RateLimiter

UA = "Synthetic Research Test test-owner@example.com"
URL = submissions_url("0000990001")
GOOD = b'{"name": "Synthetic Widgets"}'
HTML = b"<html><body>Synthetic error page</body></html>"
TTL = timedelta(hours=1)


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 1, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


def _client(cache: MemoryResponseCache, clock: Clock) -> EdgarClient:
    return EdgarClient(
        user_agent=UA,
        cache=cache,
        limiter=RateLimiter(2, clock=lambda: 0.0, sleep=lambda _s: None),
        cache_ttl=TTL,
        clock=clock,
    )


def _corrupt_gzip(_request: httpx.Request) -> httpx.Response:
    def body() -> Iterator[bytes]:  # streamed, so decoding fails while the client reads it
        yield b"this is not a gzip stream"

    return httpx.Response(200, headers={"Content-Encoding": "gzip"}, content=body())


def test_non_json_200_is_not_cached() -> None:
    cache = MemoryResponseCache()
    with respx.mock() as mock, _client(cache, Clock()) as client:
        route = mock.get(URL)
        route.side_effect = [
            httpx.Response(200, content=HTML, headers={"ETag": '"error-page"'}),
            httpx.Response(200, content=GOOD),
        ]
        with pytest.raises(EdgarHttpError) as excinfo:
            client.get_json(URL)
        assert excinfo.value.status_code == 502
        assert cache.get(URL) is None
        # Within the TTL: the next call asks SEC again instead of replaying the error page.
        doc, result = client.get_json(URL)
    assert doc == {"name": "Synthetic Widgets"} and result.origin == "network"
    assert "If-None-Match" not in route.calls[1].request.headers


def test_non_json_200_keeps_the_previous_good_entry() -> None:
    cache, clock = MemoryResponseCache(), Clock()
    with respx.mock() as mock, _client(cache, clock) as client:
        route = mock.get(URL)
        route.side_effect = [
            httpx.Response(200, content=GOOD, headers={"ETag": '"good"'}),
            httpx.Response(200, content=HTML, headers={"ETag": '"error-page"'}),
            httpx.Response(304),
        ]
        client.get_json(URL)
        clock.now += 2 * TTL
        with pytest.raises(EdgarHttpError):
            client.get_json(URL)
        doc, result = client.get_json(URL)
    assert route.calls[2].request.headers["If-None-Match"] == '"good"'
    assert doc == {"name": "Synthetic Widgets"} and result.origin == "not_modified"


@pytest.mark.parametrize("age", [timedelta(0), 2 * TTL], ids=["fresh", "expired"])
def test_non_json_entry_already_in_the_cache_is_replaced(age: timedelta) -> None:
    """Entries stored before the fix must not be served or revalidated with their own ETag."""
    cache, clock = MemoryResponseCache(), Clock()
    with respx.mock() as mock, _client(cache, clock) as client:
        route = mock.get(URL).respond(200, content=GOOD)
        client.get(URL)
        entry = cache.get(URL)
        assert entry is not None
        cache.put(replace(entry, body=HTML, etag='"error-page"'))
        clock.now += age
        doc, result = client.get_json(URL)
    assert doc == {"name": "Synthetic Widgets"} and result.origin == "network"
    assert "If-None-Match" not in route.calls[1].request.headers
    stored = cache.get(URL)
    assert stored is not None and stored.body == GOOD


def test_non_json_documents_are_still_cached_by_get() -> None:
    cache = MemoryResponseCache()  # filing documents are HTML and use get(), not get_json()
    with respx.mock() as mock, _client(cache, Clock()) as client:
        route = mock.get(URL).respond(200, content=HTML)
        client.get(URL)
        assert client.get(URL).origin == "cache"
    assert route.call_count == 1


def test_corrupt_compressed_body_is_retried() -> None:
    with respx.mock() as mock, _client(MemoryResponseCache(), Clock()) as client:
        route = mock.get(URL)
        replies = iter([_corrupt_gzip, lambda _r: httpx.Response(200, content=GOOD)])
        route.side_effect = lambda request: next(replies)(request)
        assert client.get(URL).body == GOOD
    assert route.call_count == 2


def test_persistently_corrupt_compressed_body_is_unavailable() -> None:
    cache = MemoryResponseCache()
    with respx.mock() as mock, _client(cache, Clock()) as client:
        route = mock.get(URL).mock(side_effect=_corrupt_gzip)
        with pytest.raises(EdgarUnavailableError):
            client.get(URL)
    assert route.call_count == 4
    assert cache.get(URL) is None
