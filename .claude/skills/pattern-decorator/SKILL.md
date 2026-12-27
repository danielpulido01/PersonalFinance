---
name: pattern-decorator
description: Implement the Decorator pattern (stack optional behaviour around an object while keeping its interface). Use when asked for Decorator, or to layer logging, retries, metrics or formatting without subclassing.
---

# Decorator

Wrap an object in another with the same interface that adds behaviour before or after delegating. Wrappers can be stacked in any combination.

## Use it when
- Optional behaviours combine freely, and subclassing each combination would explode.
- You must extend an object you cannot or should not modify.

## Prefer something simpler when
- One function needs wrapping: use a Python `@decorator` with `functools.wraps`. It is the same idea at function level.
- The behaviour is always on: put it in the class.
- The wrapper controls *whether or when* the target is reached (cache, access, lazy loading): use `pattern-proxy`.
- Handlers may stop the request: use `pattern-chain-of-responsibility`.

## Steps
1. Extract the interface shared by the real object and the wrappers. Keep it small, because every wrapper implements all of it.
2. Write each wrapper to accept that interface, store it and delegate to it.
3. Keep one concern per wrapper.
4. Assemble the stack in one place, and record why the order matters.
5. Replace feature flags or combination subclasses with that assembly.

## Example
```python
from collections.abc import Callable
from typing import Protocol


class Fetcher(Protocol):
    def fetch(self, key: str) -> str: ...


class FlakyFetcher:
    def __init__(self, failures: int) -> None:
        self._failures = failures

    def fetch(self, key: str) -> str:
        if self._failures > 0:
            self._failures -= 1
            raise TimeoutError(key)
        return f"value:{key}"


class RetryingFetcher:
    def __init__(self, inner: Fetcher, attempts: int) -> None:
        if attempts < 1:
            raise ValueError("attempts must be at least 1")
        self._inner = inner
        self._attempts = attempts

    def fetch(self, key: str) -> str:
        for _ in range(self._attempts - 1):
            try:
                return self._inner.fetch(key)
            except TimeoutError:
                continue
        return self._inner.fetch(key)  # last attempt: let the error out


class LoggingFetcher:
    def __init__(self, inner: Fetcher, log: Callable[[str], None]) -> None:
        self._inner = inner
        self._log = log

    def fetch(self, key: str) -> str:
        self._log(f"fetch {key}")
        return self._inner.fetch(key)


outer: list[str] = []
assert LoggingFetcher(RetryingFetcher(FlakyFetcher(2), 3), outer.append).fetch("a") == "value:a"
assert outer == ["fetch a"]  # logs once per request

inner: list[str] = []
assert RetryingFetcher(LoggingFetcher(FlakyFetcher(2), inner.append), 3).fetch("a") == "value:a"
assert inner == ["fetch a"] * 3  # logs once per attempt
```

## Pitfalls
- Order changes the meaning, as the example shows. Test the assembled stack.
- `isinstance` or identity checks on the wrapped object stop working.
- Retrying operations that are not idempotent.

## Done when
- Any wrapper can be removed from the assembly without touching other code.
- Each wrapper is tested with a fake inner object, including the error path.

Reference: https://refactoring.guru/design-patterns/decorator
