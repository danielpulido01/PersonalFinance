from __future__ import annotations

from app.auth.ratelimit import GLOBAL_MULTIPLIER, LoginRateLimiter


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_throttles_after_max_failures_then_recovers() -> None:
    clock = FakeClock()
    limiter = LoginRateLimiter(3, 60, clock=clock)
    for _ in range(3):
        assert limiter.retry_after("a") is None
        limiter.record_failure("a")
    assert limiter.retry_after("a") == 60
    assert limiter.retry_after("b") is None  # other clients unaffected
    clock.now += 30
    assert limiter.retry_after("a") == 30
    clock.now += 30
    assert limiter.retry_after("a") is None


def test_success_resets_client_bucket() -> None:
    limiter = LoginRateLimiter(2, 60, clock=FakeClock())
    limiter.record_failure("a")
    limiter.reset("a")
    limiter.record_failure("a")
    assert limiter.retry_after("a") is None


def test_global_cap_across_clients() -> None:
    limiter = LoginRateLimiter(2, 60, clock=FakeClock())
    for i in range(2 * GLOBAL_MULTIPLIER):
        limiter.record_failure(f"client-{i}")
    assert limiter.retry_after("fresh-client") is not None
