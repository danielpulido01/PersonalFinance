---
name: pattern-template-method
description: Implement the Template Method pattern (a base class fixes the algorithm's order and subclasses fill in steps). Use when asked for Template Method, or when several classes duplicate one procedure with small differences.
---

# Template Method

Write the invariant sequence once in a base class, and leave the varying steps as methods for subclasses to override.

## Use it when
- Several classes follow the same procedure and differ in a few steps.
- The order must be enforced, for example validate before save.

## Prefer something simpler when
- One or two steps vary: pass them as functions. Composition is easier to test and combine.
- The whole algorithm varies: use `pattern-strategy`.
- Variants need different combinations of steps, which single inheritance handles badly.

## Steps
1. Put the duplicated procedures side by side, and mark each step as identical, varying or optional.
2. Create the base class with the public template method, and mark it `@final`.
3. Move identical steps into the base class.
4. Declare varying steps as `@abstractmethod`. Give optional hooks a harmless default.
5. Reduce each class to its varying steps.
6. Keep the number of steps small, and document what each may assume and must return.

## Example
```python
from abc import ABC, abstractmethod
from decimal import Decimal
from typing import final


class StatementParser(ABC):
    @final
    def parse(self, text: str) -> list[Decimal]:
        """Fixed order: split, skip, convert, check."""
        lines = [line for line in text.splitlines() if line.strip()]
        amounts = [self.amount(line) for line in lines[self.header_lines() :]]
        if not amounts:
            raise ValueError("statement has no rows")
        return amounts

    @abstractmethod
    def amount(self, line: str) -> Decimal:
        """Convert one non-blank data line."""

    def header_lines(self) -> int:
        """Hook: number of leading lines to skip."""
        return 0


class CommaParser(StatementParser):
    def amount(self, line: str) -> Decimal:
        return Decimal(line.split(",")[1])

    def header_lines(self) -> int:
        return 1


class PipeParser(StatementParser):
    def amount(self, line: str) -> Decimal:
        return -Decimal(line.split("|")[0])


assert CommaParser().parse("day,amount\n\n1,5.5") == [Decimal("5.5")]
assert PipeParser().parse("3|rent\n4|food") == [Decimal(-3), Decimal(-4)]
try:
    CommaParser().parse("day,amount")
except ValueError as exc:
    assert str(exc) == "statement has no rows"
else:
    raise AssertionError("empty statement accepted")
```

## Pitfalls
- Overrides that must remember to call `super()`. Use a separate hook instead.
- Deep hierarchies, where following one run means jumping between files.
- Subclasses that weaken a step's contract, such as returning `None` for a failure.

## Done when
- The sequence exists once, and no subclass overrides the template method.
- The base is tested with a minimal subclass, and each subclass only for its own steps.

Reference: https://refactoring.guru/design-patterns/template-method
