"""Shared outbound HTTP rules (``app.core.http``). Synthetic values, no network."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from itertools import pairwise

import httpx2
import pytest

from app.core.http import (
    RateLimiter,
    ResponseTooLargeError,
    UrlNotAllowedError,
    check_url,
    exponential_backoff,
    read_capped,
    retry_after_seconds,
)

HOSTS = frozenset({"api.example.com"})


@pytest.mark.parametrize(
    "url",
    [
        "https://api.example.com/x?key=1",
        "https://API.EXAMPLE.COM/x",
        "https://api.example.com:443/x",
    ],
)
def test_allowed_urls(url: str) -> None:
    check_url(url, HOSTS)


@pytest.mark.parametrize(
    "url",
    [
        "",
        "/relative",
        "//api.example.com/x",
        "http://api.example.com/x",
        "ftp://api.example.com/x",
        "https://evil.example/x",
        "https://api.example.com.evil.example/x",
        "https://sub.api.example.com/x",
        "https://api.example.com./x",
        "https://user@api.example.com/x",
        "https://user:pw@api.example.com/x",
        "https://api.example.com@evil.example/x",
        "https://evil.example\\@api.example.com/x",
        "https://api.example.com:8443/x",
        "https://api.example.com:0/x",
        "https://api.example.com:notaport/x",
        "https://[api.example.com/x",
    ],
)
def test_other_urls_are_refused_without_quoting_them(url: str) -> None:
    with pytest.raises(UrlNotAllowedError) as info:
        check_url(url, HOSTS)
    assert str(info.value) == "url_not_allowed"
    assert info.value.__cause__ is None and info.value.__context__ is None


def test_read_capped_stops_at_the_limit() -> None:
    pulled = 0

    def chunks() -> Iterator[bytes]:
        nonlocal pulled
        for _ in range(100):
            pulled += 1
            yield b"x" * 10

    with pytest.raises(ResponseTooLargeError):
        read_capped(httpx2.Response(200, content=chunks()), 25)
    assert pulled == 3
    assert read_capped(httpx2.Response(200, content=b"x" * 25), 25) == b"x" * 25
    assert read_capped(httpx2.Response(200, content=b""), 0) == b""


def test_read_capped_refuses_a_large_declared_size_without_reading() -> None:
    def unread() -> Iterator[bytes]:
        raise AssertionError("the body was read")
        yield b""

    response = httpx2.Response(200, headers={"Content-Length": "26"}, content=unread())
    with pytest.raises(ResponseTooLargeError):
        read_capped(response, 25)


@pytest.mark.parametrize(
    ("header", "seconds"),
    [
        (None, None),
        ("", None),
        ("0", 0.0),
        (" 7 ", 7.0),
        ("2.5", 2.5),
        ("120000", 120000.0),
        ("-5", None),
        ("nan", None),
        ("inf", None),
        ("1e3", None),
        ("\u00b2", None),  # a "digit" that float() rejects
        ("Wed, 21 Oct 2026 07:28:00 GMT", None),
    ],
)
def test_retry_after_seconds(header: str | None, seconds: float | None) -> None:
    headers = {} if header is None else {"Retry-After": header.encode("latin-1")}
    assert retry_after_seconds(httpx2.Response(429, headers=headers)) == seconds


def test_exponential_backoff() -> None:
    assert [exponential_backoff(n, base=2, cap=30) for n in range(1, 7)] == [2, 4, 8, 16, 30, 30]
    assert exponential_backoff(10_000, base=1, cap=60) == 60
    with pytest.raises(ValueError, match="attempt"):
        exponential_backoff(0, base=1, cap=60)


# --- rate limiter


class FakeTime:
    """Virtual clock; every sleep takes ``late`` seconds longer than asked."""

    def __init__(self, late: float = 0.0) -> None:
        self.now = 1000.0
        self.late = late
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds + self.late


def test_rate_limiter_spacing_is_measured_from_the_real_send_time() -> None:
    fake = FakeTime(late=0.25)
    limiter = RateLimiter(1, clock=fake.clock, sleep=fake.sleep)
    sent = []
    for _ in range(4):
        limiter.acquire()
        sent.append(fake.now)
    assert sent == [1000.0, 1001.25, 1002.5, 1003.75]  # late wake-ups never shorten a gap


def test_rate_limiter_does_not_wait_when_idle() -> None:
    fake = FakeTime()
    limiter = RateLimiter(2, clock=fake.clock, sleep=fake.sleep)
    limiter.acquire()
    fake.now += 5
    limiter.acquire()
    assert fake.sleeps == []


def test_penalty_delays_the_next_slot_and_never_shortens_it() -> None:
    fake = FakeTime()
    limiter = RateLimiter(2, clock=fake.clock, sleep=fake.sleep)
    limiter.acquire()
    limiter.penalize(7)
    limiter.penalize(3)
    limiter.penalize(-1)
    limiter.acquire()
    assert fake.sleeps == [7.0]


def test_penalize_does_not_block_while_another_caller_waits() -> None:
    waiting, release = threading.Event(), threading.Event()

    def sleep(_seconds: float) -> None:
        waiting.set()
        assert release.wait(5)

    limiter = RateLimiter(1, clock=lambda: 0.0, sleep=sleep)
    limiter.acquire()
    waiter = threading.Thread(target=limiter.acquire)
    waiter.start()
    try:
        assert waiting.wait(5)
        started = time.monotonic()
        limiter.penalize(10)
        assert time.monotonic() - started < 1
    finally:
        release.set()
        waiter.join(5)
    assert not waiter.is_alive()


def test_per_minute_limit_is_a_rolling_window() -> None:
    fake = FakeTime(late=0.25)
    limiter = RateLimiter(1, per_minute=3, clock=fake.clock, sleep=fake.sleep)
    sent = []
    for _ in range(12):
        limiter.acquire()
        sent.append(fake.now)
    assert all(b - a >= 1 for a, b in pairwise(sent))
    assert all(later - first >= 60 for first, later in zip(sent, sent[3:], strict=False))
    assert sent[3] == sent[0] + 60.25  # and no longer than needed (plus the late wake-up)


def test_per_minute_must_be_positive() -> None:
    with pytest.raises(ValueError, match="per_minute"):
        RateLimiter(1, per_minute=0)


def test_rate_must_be_positive() -> None:
    with pytest.raises(ValueError, match="positive"):
        RateLimiter(0)
