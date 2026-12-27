---
name: pattern-state
description: Implement the State pattern (behaviour changes with an object's current state, with explicit transitions). Use when asked for State or a state machine, or when many methods branch on the same status field.
---

# State

Give each state its own object holding the behaviour valid in that state. The context delegates to its current state, and transitions are explicit.

## Use it when
- Several methods repeat the same `if status == ...` branches.
- States differ in *behaviour*, not only in what may follow.

## Prefer something simpler when
- Only the allowed transitions matter: an enum plus a transition table is clearer and maps directly to a database column.
- There are two states and one branch: keep the `if`.
- The caller picks the behaviour and it does not move by itself: use `pattern-strategy`.
- In TypeScript, a discriminated union with an exhaustive `switch` often suffices, as in `useReducer`.

## Steps
1. Write the state and event table, including the events that are illegal in each state.
2. Define the state interface with one method per event, returning the next state.
3. Provide a base whose methods reject the event, so that illegal is the default.
4. Implement each state by overriding only its legal events.
5. Have the context hold the state and apply the returned one. Keep shared data in the context.
6. If it is persisted, store a stable name and map it back to a state on load.

## Example
```python
from __future__ import annotations


class IllegalTransitionError(Exception):
    pass


class State:
    """Default: every event is illegal."""

    name = "abstract"

    def submit(self, doc: Document) -> State:
        raise IllegalTransitionError(f"submit from {self.name}")

    def approve(self, doc: Document) -> State:
        raise IllegalTransitionError(f"approve from {self.name}")


class DraftState(State):
    name = "draft"

    def submit(self, doc: Document) -> State:
        if not doc.body:
            raise ValueError("empty document")
        return InReview()


class InReview(State):
    name = "in_review"

    def approve(self, doc: Document) -> State:
        doc.log.append("published")
        return Published()


class Published(State):
    name = "published"


class Document:
    def __init__(self, body: str) -> None:
        self.body = body
        self.log: list[str] = []
        self._state: State = DraftState()

    @property
    def status(self) -> str:
        return self._state.name

    def submit(self) -> None:
        self._state = self._state.submit(self)

    def approve(self) -> None:
        self._state = self._state.approve(self)


doc = Document("text")
doc.submit()
doc.approve()
assert (doc.status, doc.log) == ("published", ["published"])
try:
    doc.submit()
except IllegalTransitionError as exc:
    assert str(exc) == "submit from published"
else:
    raise AssertionError("illegal transition accepted")
```

## Pitfalls
- Leaving status checks in the context, so there are two sources of truth.
- Letting outside code assign the state directly.
- Concurrent transitions on a stored row. Lock it or update conditionally on the old status.

## Done when
- No method outside the states branches on the status.
- A parametrised test covers every state and event pair, legal and illegal.

## In this repo
Import stages use the table approach: `can_transition` in `backend/app/ingestion/enums.py`. Extend it unless per-state behaviour really diverges.

Reference: https://refactoring.guru/design-patterns/state
