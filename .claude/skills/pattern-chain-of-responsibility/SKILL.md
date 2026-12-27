---
name: pattern-chain-of-responsibility
description: Implement the Chain of Responsibility pattern (pass a request through ordered handlers until one handles or stops it). Use when asked for this pattern, middleware, or ordered fallback, approval or validation steps.
---

# Chain of Responsibility

Turn a sequence of checks or attempts into separate handlers in an ordered chain. Each handler deals with the request or passes it on.

## Use it when
- One function holds a growing sequence of independent checks or fallbacks.
- The set or order of handlers varies by configuration or context.

## Prefer something simpler when
- The steps are few and fixed: write plain sequential code with early returns.
- Exactly one handler matches a known key: use a dict lookup.
- Every step always runs and transforms the data: write a pipeline of functions.

## Steps
1. Choose the semantics and write them down: *first match wins*, or *any handler may veto*.
2. Define a handler signature with an explicit "not mine" result, such as `None`.
3. Extract each branch into a handler that knows nothing about its neighbours.
4. Run them from an ordered list. Use linked handlers with a `next` callable only when a handler must act both before and after the rest, as middleware does.
5. Define what happens when nobody handles the request.
6. Assemble the order in one place.

## Example
```python
from collections.abc import Callable, Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class Transaction:
    description: str
    merchant: str | None = None


Handler = Callable[[Transaction], str | None]


def by_known_merchant(tx: Transaction) -> str | None:
    return {"Corner Shop": "groceries"}.get(tx.merchant or "")


def by_keyword(tx: Transaction) -> str | None:
    return "transport" if "taxi" in tx.description.lower() else None


class Categorizer:
    """First match wins, so handlers are ordered from most to least specific."""

    def __init__(self, handlers: Sequence[Handler]) -> None:
        self._handlers = tuple(handlers)

    def categorize(self, tx: Transaction) -> str | None:
        for handler in self._handlers:
            category = handler(tx)
            if category is not None:
                return category
        return None  # unhandled stays unknown; the caller decides


chain = Categorizer([by_known_merchant, by_keyword])
assert chain.categorize(Transaction("taxi to shop", "Corner Shop")) == "groceries"
assert chain.categorize(Transaction("Night TAXI")) == "transport"
assert chain.categorize(Transaction("???")) is None
```

## Pitfalls
- Requests that fall off the end unnoticed.
- Testing truthiness instead of `is not None`, which skips valid falsy results.
- Hidden dependence between handlers through shared mutable state.

## Done when
- A handler can be added or reordered only at the assembly point.
- Tests cover each handler alone, precedence between two matches, and the unhandled case.

## In this repo
`suggest` in `backend/app/intelligence/categorization/engine.py` is first-match-wins over ordered rules, then keywords, as plain loops. Extend it there. HTTP middleware lives in `backend/app/core/middleware.py`.

Reference: https://refactoring.guru/design-patterns/chain-of-responsibility
