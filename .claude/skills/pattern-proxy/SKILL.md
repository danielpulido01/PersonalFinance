---
name: pattern-proxy
description: Implement the Proxy pattern (a stand-in with the same interface that controls access to the real object). Use when asked for Proxy, or for transparent caching, lazy loading, access checks or remote access.
---

# Proxy

Place an object with the same interface in front of the real one. It decides whether, when and how the real object is reached.

## Use it when
- Creating the real object is expensive and often unnecessary (lazy proxy).
- Calls need caching, authorisation or rate limiting, and callers should not change.

## Prefer something simpler when
- Caching one pure function: `functools.lru_cache`. Lazy attribute: `functools.cached_property`.
- You are adding stackable behaviour and always delegate: use `pattern-decorator`.
- The interface has to change: use `pattern-adapter`.

## Steps
1. Extract the interface callers use, if there is none.
2. Create the proxy with that interface. It holds the real object, or a factory for lazy creation.
3. State the policy precisely: cache key, expiry, invalidation and what happens on error, or who may call what.
4. Delegate everything else unchanged.
5. Swap the proxy in at the wiring point. Callers should not notice.

## Example
```python
from collections.abc import Callable
from decimal import Decimal
from typing import Protocol


class PriceSource(Protocol):
    def price(self, symbol: str) -> Decimal | None: ...


class RemotePrices:
    def __init__(self) -> None:
        self.calls = 0

    def price(self, symbol: str) -> Decimal | None:
        self.calls += 1
        return {"AAA": Decimal("10")}.get(symbol)


class CachingPrices:
    """Caches known prices for ``ttl`` seconds. Unknown prices are asked for again."""

    def __init__(self, real: PriceSource, ttl: float, clock: Callable[[], float]) -> None:
        self._real = real
        self._ttl = ttl
        self._clock = clock
        self._cache: dict[str, tuple[float, Decimal]] = {}

    def price(self, symbol: str) -> Decimal | None:
        hit = self._cache.get(symbol)
        if hit is not None and self._clock() < hit[0]:
            return hit[1]
        value = self._real.price(symbol)
        if value is None:
            self._cache.pop(symbol, None)
        else:
            self._cache[symbol] = (self._clock() + self._ttl, value)
        return value


now = 0.0
remote = RemotePrices()
prices: PriceSource = CachingPrices(remote, ttl=60, clock=lambda: now)
assert prices.price("AAA") == prices.price("AAA") == Decimal("10")
assert remote.calls == 1
now = 60.0
prices.price("AAA")
assert remote.calls == 2
```

Pass `time.monotonic` as the clock in production. An injected clock lets tests avoid sleeping.

## Pitfalls
- Cache keys that omit the user or workspace leak data between them.
- Hiding slow or failing remote calls so completely that callers ignore errors.
- Unbounded caches, and lazy creation without a lock in threaded code.

## Done when
- Callers are unchanged, and the real object and the proxy pass the same contract tests.
- Tests cover hit, miss, expiry and error, or allowed and denied.

Reference: https://refactoring.guru/design-patterns/proxy
