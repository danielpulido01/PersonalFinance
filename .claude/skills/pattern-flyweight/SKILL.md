---
name: pattern-flyweight
description: Implement the Flyweight pattern (share immutable state between very many objects to save memory). Use when asked for Flyweight, or when profiling shows huge numbers of objects repeating the same data.
---

# Flyweight

Split object state into *intrinsic* (repeated, context-free, shareable) and *extrinsic* (unique to each use). Store each intrinsic value once and refer to it.

## Use it when
- A measurement shows that a large number of objects with duplicated data is a memory problem.
- The repeated part can be made immutable.

## Prefer something simpler when
- You have not measured: this is an optimisation, so profile first (`tracemalloc`, a browser heap snapshot).
- Only strings repeat: use `sys.intern`.
- `@dataclass(slots=True)`, streaming with a generator, or a columnar array solves it.
- You want one instance overall: use `pattern-singleton`.

## Steps
1. Record baseline memory with realistic volume.
2. Sort the fields into intrinsic and extrinsic.
3. Extract the intrinsic fields into a frozen class.
4. Add a factory that returns the existing instance for a key, or creates it.
5. Hold a reference to the flyweight plus the extrinsic fields in each context object.
6. Bound the pool or use weak references if keys are unbounded.
7. Measure again. Revert if the gain is small.

## Example
```python
from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True, slots=True)
class Instrument:
    """Intrinsic: identical for every trade of the same symbol."""

    symbol: str
    exchange: str
    currency: str


class InstrumentPool:
    def __init__(self) -> None:
        self._items: dict[tuple[str, str, str], Instrument] = {}

    def get(self, symbol: str, exchange: str, currency: str) -> Instrument:
        key = (symbol, exchange, currency)  # every intrinsic field is part of the key
        return self._items.setdefault(key, Instrument(*key))

    def __len__(self) -> int:
        return len(self._items)


@dataclass(frozen=True, slots=True)
class Trade:
    """Extrinsic: unique to each trade."""

    instrument: Instrument
    quantity: Decimal


pool = InstrumentPool()
trades = [Trade(pool.get(f"S{i % 3}", "XNYS", "USD"), Decimal(i)) for i in range(9_000)]
assert len(pool) == 3
assert trades[0].instrument is trades[3].instrument
```

## Pitfalls
- Mutable shared state: one change appears everywhere.
- An incomplete key that merges distinct values.
- A pool that never shrinks becomes a leak.

## Done when
- Before and after memory figures are recorded and justify the extra structure.
- Tests show that equal keys return the same object and different keys do not.

Reference: https://refactoring.guru/design-patterns/flyweight
