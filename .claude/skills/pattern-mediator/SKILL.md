---
name: pattern-mediator
description: Implement the Mediator pattern (components coordinate through one hub instead of calling each other). Use when asked for Mediator, or when interdependent widgets or services form a tangle of mutual references.
---

# Mediator

Replace many-to-many references between components with a hub. Components report what happened, and the hub decides what follows.

## Use it when
- Changing one component means changing several peers.
- Components cannot be reused because they know their neighbours.
- Interaction rules are spread out and hard to find.

## Prefer something simpler when
- Two components interact: a direct reference is clearer.
- Notifications go one way to unknown listeners: use `pattern-observer`.
- You are simplifying calls *into* a subsystem whose parts do not call back: use `pattern-facade`.

## Steps
1. Draw who calls whom. Apply the pattern only if it is a mesh.
2. List the interaction rules ("when A changes, B is cleared").
3. Remove peer references from the components, and give each a way to report events (a callback or mediator interface).
4. Put the rules in the mediator, with one clear method per rule.
5. Keep behaviour that concerns one component inside that component.
6. Create the components and the mediator together at one wiring point.

## Example
```python
from collections.abc import Callable


class Select:
    """Knows its own state and how to report a change. Knows no peers."""

    def __init__(self, on_change: Callable[[], None]) -> None:
        self.options: tuple[str, ...] = ()
        self.value: str | None = None
        self._on_change = on_change

    def choose(self, value: str) -> None:
        if value not in self.options:
            raise ValueError(value)
        self.value = value
        self._on_change()

    def load(self, options: tuple[str, ...]) -> None:
        """Reset by the mediator. Deliberately does not report, to avoid loops."""
        self.options = options
        self.value = None


class TransferForm:
    """Mediator: every cross-field rule is here."""

    def __init__(self, accounts: tuple[str, ...]) -> None:
        self._accounts = accounts
        self.source = Select(self._source_changed)
        self.target = Select(self._target_changed)
        self.can_submit = False
        self.source.load(accounts)

    def _source_changed(self) -> None:
        self.target.load(tuple(a for a in self._accounts if a != self.source.value))
        self.can_submit = False

    def _target_changed(self) -> None:
        self.can_submit = self.source.value is not None


form = TransferForm(("cash", "savings", "broker"))
form.source.choose("cash")
assert form.target.options == ("savings", "broker")
form.target.choose("savings")
assert form.can_submit
form.source.choose("savings")
assert form.target.value is None and not form.can_submit
```

In React this is lifting state up: the parent owns the state and rules, and children receive props and callbacks.

## Pitfalls
- A mediator that absorbs business logic becomes a god object. Split it by workflow.
- Event loops, where a reaction triggers its own cause.

## Done when
- No component imports or references a peer.
- Rules are tested through the mediator, and components are tested alone.

Reference: https://refactoring.guru/design-patterns/mediator
