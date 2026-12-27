---
name: pattern-memento
description: Implement the Memento pattern (capture and restore an object's state without exposing its internals). Use when asked for Memento, snapshots, checkpoints, draft restore, or undo by restoring earlier state.
---

# Memento

The object itself produces an opaque snapshot of its state and can restore from it. Whoever stores the snapshots cannot look inside or alter them.

## Use it when
- You need undo, rollback or checkpoints, and reversing operations is harder than saving state.
- Reading the fields from outside would break encapsulation.

## Prefer something simpler when
- The state is already an immutable value: keep the old references in a list. No pattern is needed, and this suits React state too.
- Operations are easily reversible or state is large: use `pattern-command` with undo.
- The change is in a database: use a transaction or savepoint.

## Steps
1. List the fields that make up restorable state. Exclude caches, handles and derived values.
2. Create an immutable memento, treated as private to the originator.
3. Add `save()` and `restore(memento)` to the originator. Copy mutable collections in *both* directions.
4. Write a caretaker that stores mementos, with a size limit.
5. If snapshots are persisted, add a schema version and validate on load. Do not unpickle untrusted data.

## Example
```python
from collections import deque
from dataclasses import dataclass


@dataclass(frozen=True)
class _Snapshot:
    title: str
    tags: tuple[str, ...]


class Draft:
    def __init__(self, title: str) -> None:
        self.title = title
        self._tags: list[str] = []

    def tag(self, name: str) -> None:
        self._tags.append(name)

    @property
    def tags(self) -> tuple[str, ...]:
        return tuple(self._tags)

    def save(self) -> _Snapshot:
        return _Snapshot(self.title, tuple(self._tags))

    def restore(self, snapshot: _Snapshot) -> None:
        self.title = snapshot.title
        self._tags = list(snapshot.tags)


class UndoStack:
    """Caretaker: stores snapshots and never reads them."""

    def __init__(self, draft: Draft, limit: int = 50) -> None:
        self._draft = draft
        self._past: deque[_Snapshot] = deque(maxlen=limit)

    def checkpoint(self) -> None:
        self._past.append(self._draft.save())

    def undo(self) -> bool:
        if not self._past:
            return False
        self._draft.restore(self._past.pop())
        return True


draft = Draft("Plan")
undo = UndoStack(draft)
undo.checkpoint()
draft.title = "Plan v2"
draft.tag("urgent")
assert undo.undo()
assert (draft.title, draft.tags) == ("Plan", ())
assert not undo.undo()
```

## Pitfalls
- Shallow snapshots that share a list with the live object.
- Unlimited history of large states.
- Restoring local state after an external effect, such as an email, that cannot be taken back.

## Done when
- A test changes nested state after saving, restores, and gets the exact original.
- The caretaker reads no memento field, and history is bounded.

## In this repo
Do not use mementos to roll back posted journal entries. They are immutable, and corrections go through reversal plus replacement in `backend/app/ledger/service.py`.

Reference: https://refactoring.guru/design-patterns/memento
