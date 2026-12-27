---
name: pattern-composite
description: Implement the Composite pattern (treat single items and nested groups uniformly in a tree). Use when asked for Composite, or when code handles part-whole hierarchies such as folders, category trees or nested rules.
---

# Composite

Give leaves and containers the same interface. A container answers by combining its children's answers, so callers never need to know which they hold.

## Use it when
- The data is a real part-whole tree of arbitrary depth.
- Callers keep writing "if group, loop; else, handle item".

## Prefer something simpler when
- Nesting has a fixed depth of one or two: use a list field.
- You need one aggregate over database rows: use a recursive query rather than loading the tree.
- Node types are fixed but operations keep growing: use `pattern-visitor` on top of the tree.

## Steps
1. Define the component interface with operations that mean something for *both* leaf and group.
2. Implement the leaf.
3. Implement the group: hold children typed as the component, and combine their results.
4. Put child management (`add`) on the group only, so that misuse is a type error.
5. Prevent cycles, by building immutable trees bottom-up or by checking in `add`.
6. Replace type checks in callers with the shared operation.

## Example
```python
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol


class Node(Protocol):
    @property
    def name(self) -> str: ...

    def total(self) -> Decimal: ...


@dataclass(frozen=True)
class Holding:
    name: str
    value: Decimal

    def total(self) -> Decimal:
        return self.value


@dataclass(frozen=True)
class Group:
    """Children are fixed at construction, so a cycle cannot be formed."""

    name: str
    children: Sequence[Node]

    def total(self) -> Decimal:
        return sum((child.total() for child in self.children), Decimal(0))


portfolio = Group(
    "all",
    (
        Holding("cash", Decimal("10")),
        Group("funds", (Holding("a", Decimal("5")), Holding("b", Decimal("7.5")))),
    ),
)
assert portfolio.total() == Decimal("22.5")
assert Group("empty", ()).total() == Decimal(0)
```

In React, a component that renders itself for `node.children` is the same structure.

## Pitfalls
- Leaf methods that raise "not supported" mean the interface is too wide.
- Deep or untrusted trees can exceed the recursion limit; use an explicit stack.
- An unknown leaf value silently summed as zero. Carry the missing state upward.

## Done when
- Callers have no leaf/group type checks.
- Tests cover a lone leaf, an empty group and at least three levels.

Reference: https://refactoring.guru/design-patterns/composite
