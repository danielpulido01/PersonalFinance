---
name: pattern-facade
description: Implement the Facade pattern (one simple entry point over a complicated subsystem). Use when asked for Facade, or when callers repeat the same multi-step orchestration of several services or library classes.
---

# Facade

Offer a small, task-oriented interface that coordinates a subsystem, so callers depend on the task rather than on the parts.

## Use it when
- Several callers repeat the same sequence of calls across several classes.
- A layer needs one clear entry point.

## Prefer something simpler when
- There is one caller and one sequence: a private function is enough.
- One class has the wrong interface: use `pattern-adapter`.
- The parts must react to each other through a hub: use `pattern-mediator`.

## Steps
1. Collect the call sequences that callers actually use, and name each by its goal (`import_file`, not `run_steps`).
2. Create a facade, a module of functions or a class with injected collaborators, with one method per goal.
3. Move ordering, wiring, transaction boundary and error translation into it.
4. Return simple result types, not subsystem objects.
5. Migrate the callers. Leave the subsystem reachable for rare advanced needs.
6. If the facade serves unrelated goals, split it.

## Example
```python
from dataclasses import dataclass
from decimal import Decimal


class Parser:
    def parse(self, text: str) -> list[tuple[str, Decimal]]:
        pairs = (line.split(",") for line in text.splitlines())
        return [(name, Decimal(amount)) for name, amount in pairs]


class Deduplicator:
    def unique(self, rows: list[tuple[str, Decimal]]) -> list[tuple[str, Decimal]]:
        return list(dict.fromkeys(rows))


class Store:
    def __init__(self) -> None:
        self.rows: list[tuple[str, Decimal]] = []

    def save(self, rows: list[tuple[str, Decimal]]) -> None:
        self.rows.extend(rows)


@dataclass(frozen=True)
class ImportSummary:
    imported: int
    duplicates: int


class StatementImport:
    """Facade: callers know one method and one result type."""

    def __init__(self, parser: Parser, dedup: Deduplicator, store: Store) -> None:
        self._parser = parser
        self._dedup = dedup
        self._store = store

    def import_text(self, text: str) -> ImportSummary:
        rows = self._parser.parse(text)
        unique = self._dedup.unique(rows)
        self._store.save(unique)
        return ImportSummary(imported=len(unique), duplicates=len(rows) - len(unique))


store = Store()
summary = StatementImport(Parser(), Deduplicator(), store).import_text("a,1\na,1\nb,2")
assert summary == ImportSummary(imported=2, duplicates=1)
assert store.rows == [("a", Decimal(1)), ("b", Decimal(2))]
```

In React, a custom hook that combines several queries and mutations is a facade for components.

## Pitfalls
- Growing into a god object. Business rules stay in the subsystem; the facade only coordinates.
- Constructing collaborators internally, which makes it impossible to test.
- Swallowing subsystem errors for the sake of simplicity.

## Done when
- Callers import the facade and none of the parts it hides.
- Tests cover the success path and a failure in the middle of the sequence.

Reference: https://refactoring.guru/design-patterns/facade
