---
name: pattern-observer
description: Implement the Observer pattern (notify a changing set of subscribers when something happens). Use when asked for Observer, pub/sub, event listeners or domain events, or when code calls a growing list of side effects.
---

# Observer

A publisher keeps a list of subscribers and tells them when an event occurs, without knowing what they do with it.

## Use it when
- Several independent reactions follow one event, and more are expected.
- Subscribers come and go at runtime.

## Prefer something simpler when
- There is one fixed reaction: call it directly. The flow stays readable.
- The reaction must succeed for the operation to count: make it an explicit step in the same transaction.
- It must survive a crash: write to a job queue or outbox table, not to in-memory observers.
- In React, use state, props and TanStack Query invalidation. For an external store use `useSyncExternalStore`.

## Steps
1. Define an immutable event type that carries what subscribers need.
2. Give the publisher `subscribe(callback)` that returns an unsubscribe function.
3. Publish *after* the state change is complete (after commit, for database work).
4. Iterate over a copy of the subscriber list, because callbacks may unsubscribe.
5. Choose the failure policy explicitly: isolate and report, or stop at the first error.
6. Subscribe at the wiring point, and unsubscribe when the subscriber's life ends.

## Example
```python
from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True)
class ImportFinished:
    batch_id: str
    rows: int


Listener = Callable[[ImportFinished], None]


class ImportEvents:
    def __init__(self, on_error: Callable[[Exception], None]) -> None:
        self._listeners: list[Listener] = []
        self._on_error = on_error

    def subscribe(self, listener: Listener) -> Callable[[], None]:
        self._listeners.append(listener)

        def unsubscribe() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return unsubscribe

    def publish(self, event: ImportFinished) -> None:
        for listener in tuple(self._listeners):
            try:
                listener(event)
            except Exception as exc:  # one bad listener must not block the others
                self._on_error(exc)


errors: list[Exception] = []
seen: list[int] = []


def broken(event: ImportFinished) -> None:
    raise RuntimeError(event.batch_id)


events = ImportEvents(errors.append)
events.subscribe(broken)
stop = events.subscribe(lambda event: seen.append(event.rows))
events.publish(ImportFinished("b1", 3))
stop()
events.publish(ImportFinished("b2", 5))
assert seen == [3]
assert len(errors) == 2
```

## Pitfalls
- Leaks from subscribers that never unsubscribe.
- Relying on notification order.
- Cascades, where a listener triggers the event it listens to.
- Swallowing errors without reporting them.

## Done when
- The publisher imports no subscriber.
- Tests cover several listeners, unsubscribing, and one listener failing.

Reference: https://refactoring.guru/design-patterns/observer
