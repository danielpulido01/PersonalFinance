---
name: pattern-builder
description: Implement the Builder pattern (assemble a complex object step by step, then validate and return it). Use when asked for Builder, or when construction has many optional parts, ordered steps or cross-field rules.
---

# Builder

Collect the parts of a complex object through named steps and produce a finished, valid object in one final `build()`.

## Use it when
- Construction happens over time (in loops or conditionally) and the object is invalid until complete.
- The same steps must yield different representations, such as SQL and a human-readable summary.
- Test data needs readable variations on a valid default.

## Prefer something simpler when
- There are just many optional parameters: keyword-only arguments with defaults, a dataclass or a Pydantic model. This covers most Python cases.
- You need a tweaked copy: `dataclasses.replace` (see `pattern-prototype`).
- In TypeScript, a typed options object does the same job.

## Steps
1. Define the immutable product and the rules a finished one must satisfy.
2. Create a builder that holds the mutable partial state.
3. Add one method per part, named in domain terms. Return `Self` if chaining helps.
4. Put cross-field validation in `build()`, and return a new immutable product.
5. Decide whether the builder is reusable after `build()`. If it is, copy its collections into the product.
6. Add a director function only if the same step sequence is repeated.

## Example
```python
from dataclasses import dataclass
from decimal import Decimal
from typing import Self


@dataclass(frozen=True)
class Line:
    account: str
    amount: Decimal


@dataclass(frozen=True)
class Entry:
    memo: str
    lines: tuple[Line, ...]


class EntryBuilder:
    def __init__(self, memo: str) -> None:
        self._memo = memo
        self._lines: list[Line] = []

    def debit(self, account: str, amount: Decimal) -> Self:
        self._lines.append(Line(account, amount))
        return self

    def credit(self, account: str, amount: Decimal) -> Self:
        self._lines.append(Line(account, -amount))
        return self

    def build(self) -> Entry:
        if len(self._lines) < 2:
            raise ValueError("entry needs at least two lines")
        if sum((line.amount for line in self._lines), Decimal(0)) != 0:
            raise ValueError("entry is not balanced")
        return Entry(self._memo, tuple(self._lines))


entry = EntryBuilder("rent").debit("housing", Decimal("500")).credit("cash", Decimal("500")).build()
assert len(entry.lines) == 2

try:
    EntryBuilder("bad").debit("housing", Decimal("1")).credit("cash", Decimal("2")).build()
except ValueError as exc:
    assert str(exc) == "entry is not balanced"
else:
    raise AssertionError("unbalanced entry was built")
```

## Pitfalls
- Exposing the half-built product.
- Sharing a mutable list between builder and product, so later steps alter a finished object.
- Mirroring every field with a setter and validating nothing; use a dataclass instead.

## Done when
- An invalid product cannot come out of `build()`, and each rule has a failing-case test.
- Building twice does not let one result affect the other.

Reference: https://refactoring.guru/design-patterns/builder
