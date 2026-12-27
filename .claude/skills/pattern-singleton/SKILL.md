---
name: pattern-singleton
description: Implement the Singleton pattern (exactly one shared instance per process) safely and testably. Use when asked for Singleton, or when settings, pools or clients must be created once and shared.
---

# Singleton

Guarantee one instance and give code a single way to reach it. The first need is common; the second creates hidden global state, so keep global access as narrow as possible.

## Use it when
- Duplicates would be wrong or wasteful: parsed settings, a connection pool, a process-wide rate limiter.

## Prefer something simpler when
- You can create the object once in the composition root and pass it in. This gives one instance without global access and is the default choice.
- "Only one" is really per request, user or test: scope it with dependency injection.
- You only want convenient access: that alone does not justify the pattern.

## Steps
1. Confirm the scope. A singleton is per *process*: several workers mean several instances. Cross-process uniqueness needs a database lock or similar.
2. Leave the class ordinary and constructible, so tests can build their own.
3. Expose one cached accessor function.
4. Call the accessor only at the edges (startup, dependency wiring) and pass the instance inward.
5. Provide a reset for tests, and a close if it holds resources.

## Example
```python
import threading
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    currency: str


_lock = threading.Lock()
_settings: Settings | None = None


def get_settings() -> Settings:
    global _settings
    with _lock:  # two threads must not both construct it
        if _settings is None:
            _settings = Settings(currency="USD")
        return _settings


def reset_settings() -> None:
    """Tests only."""
    global _settings
    with _lock:
        _settings = None


def format_total(total: str, settings: Settings) -> str:  # receives it, does not fetch it
    return f"{total} {settings.currency}"


before = get_settings()
assert get_settings() is before
assert format_total("5.00", Settings(currency="CRC")) == "5.00 CRC"
reset_settings()
assert get_settings() is not before
```

`functools.lru_cache(maxsize=1)` on a zero-argument factory is the shorter form, with `cache_clear()` as the reset. It keeps its cache consistent across threads, but concurrent first calls may run the factory more than once, so use a lock when construction has side effects. In TypeScript, a module-level constant is already one instance per module graph.

## Pitfalls
- Overriding `__new__`: `__init__` runs again on every call and subclassing breaks.
- Mutable singleton state leaking between tests or requests.
- Creating it at import time, which triggers I/O on import and breaks forked workers.

## Done when
- Business code receives the instance as a parameter.
- Tests can substitute or reset it, and pass in any order.

## In this repo
`backend/app/core/config.py` caches settings with `lru_cache(maxsize=1)`. Follow it.

Reference: https://refactoring.guru/design-patterns/singleton
