---
name: pattern-command
description: Implement the Command pattern (represent an action as an object that can be queued, logged, retried or undone). Use when asked for Command, undo/redo, job queues, macros or decoupled UI actions.
---

# Command

Package an operation with its arguments so that it can be stored, passed around, scheduled, audited or reversed separately from the code that requested it.

## Use it when
- Actions must be queued, retried, recorded, batched or undone.
- Several triggers (button, shortcut, API) start the same action.

## Prefer something simpler when
- The action runs immediately and is then forgotten: call the function.
- You only need deferral within a process: pass a closure or `functools.partial`.
- You need to restore whole-object state rather than reverse operations: use `pattern-memento`.

## Steps
1. List the actions and the data each one needs. That data becomes the command's fields.
2. Define the command interface: `execute()`, plus `undo()` only if it is required.
3. Keep commands thin. They call a receiver, which owns the business logic.
4. Write the invoker (queue, history, button), which knows only the interface.
5. For undo, decide what each command captures, and clear the redo stack when a new command runs.
6. If commands cross a process boundary, store a type name plus serialisable data, look the handler up in a registry, and make handlers idempotent.

## Example
```python
from dataclasses import dataclass, field
from typing import Protocol


class Command(Protocol):
    def execute(self) -> None: ...

    def undo(self) -> None: ...


@dataclass
class Budget:
    limits: dict[str, int] = field(default_factory=dict)


@dataclass
class SetLimit:
    budget: Budget
    category: str
    limit: int
    _previous: int | None = field(default=None, init=False)

    def execute(self) -> None:
        self._previous = self.budget.limits.get(self.category)
        self.budget.limits[self.category] = self.limit

    def undo(self) -> None:
        if self._previous is None:
            del self.budget.limits[self.category]
        else:
            self.budget.limits[self.category] = self._previous


class History:
    def __init__(self) -> None:
        self._done: list[Command] = []
        self._undone: list[Command] = []

    def run(self, command: Command) -> None:
        command.execute()  # recorded only if it succeeds
        self._done.append(command)
        self._undone.clear()

    def undo(self) -> None:
        if self._done:
            command = self._done.pop()
            command.undo()
            self._undone.append(command)

    def redo(self) -> None:
        if self._undone:
            command = self._undone.pop()
            command.execute()
            self._done.append(command)


budget, history = Budget(), History()
history.run(SetLimit(budget, "food", 100))
history.run(SetLimit(budget, "food", 150))
history.undo()
assert budget.limits == {"food": 100}
history.redo()
assert budget.limits == {"food": 150}
history.undo()
history.undo()
assert budget.limits == {}
```

In React, a `useReducer` action is a command expressed as data.

## Pitfalls
- Storing live objects or sessions in a queued command. Store identifiers.
- Undo that assumes nothing else changed the state.
- Retrying commands that are not idempotent.

## Done when
- The invoker has no knowledge of concrete commands.
- Tests check that execute then undo restores the exact state, and that a failed execute is not recorded.

## In this repo
- Background work already follows this shape: `backend/app/jobs/registry.py` maps a job type to an idempotent handler. Add a handler there, not a new queue.
- Never undo a posted journal entry by editing or deleting it. Use `reverse_entry` or `correct_entry` in `backend/app/ledger/service.py`.

Reference: https://refactoring.guru/design-patterns/command
