---
name: pattern-visitor
description: Implement the Visitor pattern (add operations over a fixed set of node types without editing them). Use when asked for Visitor or double dispatch, or for many operations over an AST, document or other heterogeneous tree.
---

# Visitor

Keep an operation on a family of types in one place, with one case per type, instead of spreading it across the types themselves.

## Use it when
- The set of types is stable, and operations over it (export, validate, evaluate) keep growing.
- Those operations do not belong in the types.

## Prefer something simpler when
- New *types* are added more often than operations: use ordinary polymorphic methods.
- You use modern Python or TypeScript: a closed union with an exhaustive `match` or `switch` gives the same result with less code. Make this the default.
- Dispatch must be open to outside types: consider `functools.singledispatch`.

## Steps
1. Confirm that types are stable and operations grow.
2. Define the closed union of types.
3. Write each operation as one function with a case per type, ending in `assert_never`, so that the type checker finds forgotten cases.
4. Decide who recurses into children (normally the operation) and be consistent.
5. Use classic `accept(visitor)` double dispatch only if the language lacks pattern matching, or plug-ins must provide visitors against an interface.

## Example: exhaustive match (preferred)
```python
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import assert_never


@dataclass(frozen=True)
class Num:
    value: Decimal


@dataclass(frozen=True)
class Add:
    left: Expr
    right: Expr


type Expr = Num | Add


def evaluate(expr: Expr) -> Decimal:
    match expr:
        case Num(value):
            return value
        case Add(left, right):
            return evaluate(left) + evaluate(right)
        case _:
            assert_never(expr)


def show(expr: Expr) -> str:
    match expr:
        case Num(value):
            return str(value)
        case Add(left, right):
            return f"({show(left)} + {show(right)})"
        case _:
            assert_never(expr)


tree = Add(Num(Decimal(1)), Add(Num(Decimal(2)), Num(Decimal(3))))
assert evaluate(tree) == 6
assert show(tree) == "(1 + (2 + 3))"
```

## Example: classic double dispatch
```python
from dataclasses import dataclass
from typing import Protocol


class Visitor[R](Protocol):
    def visit_text(self, node: "Text") -> R: ...

    def visit_link(self, node: "Link") -> R: ...


@dataclass(frozen=True)
class Text:
    body: str

    def accept[R](self, visitor: Visitor[R]) -> R:
        return visitor.visit_text(self)


@dataclass(frozen=True)
class Link:
    label: str
    url: str

    def accept[R](self, visitor: Visitor[R]) -> R:
        return visitor.visit_link(self)


class PlainText:
    def visit_text(self, node: Text) -> str:
        return node.body

    def visit_link(self, node: Link) -> str:
        return f"{node.label} <{node.url}>"


nodes: list[Text | Link] = [Text("see "), Link("docs", "/docs")]
assert "".join(node.accept(PlainText()) for node in nodes) == "see docs </docs>"
```

## Pitfalls
- A catch-all case that hides a newly added type. Use `assert_never`.
- Reaching into private fields of the nodes.
- Recursing in both the node and the visitor, which visits children twice.

## Done when
- A new operation changes no node class.
- Removing one case makes mypy or tsc fail, and each operation is tested on every type.

Reference: https://refactoring.guru/design-patterns/visitor
