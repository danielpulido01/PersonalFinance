---
name: pattern-prototype
description: Implement the Prototype pattern (create objects by cloning a configured instance). Use when asked for Prototype or clone support, or when code copies objects field by field or needs variations of a preset.
---

# Prototype

Let an object produce its own copy, so callers can duplicate or vary a configured instance without knowing its concrete class or how it was set up.

## Use it when
- Setup is costly or intricate and you need many near-identical instances.
- You hold objects through an interface and must copy them without `isinstance` checks.
- Users pick from presets and adjust them.

## Prefer something simpler when
- The object is an immutable dataclass: call `dataclasses.replace(obj, field=...)`. For Pydantic use `model_copy(update=...)`, which does not re-validate the update.
- In TypeScript use spread for flat data, or `structuredClone` for nested plain data (it drops class prototypes and rejects functions).
- The object never changes: share it, do not copy it (see `pattern-flyweight`).

## Steps
1. List every field and mark it *share* (immutable or a service handle), *deep copy* (owned mutable state) or *reset* (identity, timestamps, locks).
2. Add a `clone()` method, or `__deepcopy__` if callers already use `copy`, that implements that table.
3. Have subclasses extend it so that no field is lost.
4. If there are named presets, keep them in a registry that returns clones, never the stored original.
5. Replace field-by-field copying in callers.

## Example
```python
import copy
import uuid
from dataclasses import dataclass, field
from typing import Self


@dataclass
class ReportTemplate:
    title: str
    columns: list[str]
    options: dict[str, list[str]] = field(default_factory=dict)
    id: uuid.UUID = field(default_factory=uuid.uuid4)

    def clone(self) -> Self:
        twin = copy.deepcopy(self)
        twin.id = uuid.uuid4()  # a copy is a new entity
        return twin


class TemplateRegistry:
    def __init__(self) -> None:
        self._presets: dict[str, ReportTemplate] = {}

    def register(self, name: str, preset: ReportTemplate) -> None:
        self._presets[name] = preset.clone()

    def create(self, name: str) -> ReportTemplate:
        return self._presets[name].clone()


registry = TemplateRegistry()
registry.register("monthly", ReportTemplate("Monthly", ["date"], {"group": ["month"]}))
first, second = registry.create("monthly"), registry.create("monthly")
first.columns.append("amount")
first.options["group"].append("year")
assert second.columns == ["date"]
assert second.options == {"group": ["month"]}
assert first.id != second.id
```

## Pitfalls
- Shallow copies that share nested lists or dicts.
- Deep-copying sessions, sockets, locks or clients. Share or reset them.
- Copying a primary key, so two entities claim one identity. ORM instances in particular should be rebuilt, not deep-copied.

## Done when
- A test mutates nested state in the clone and shows the original unchanged.
- Identity fields differ, and shared services are the same object.

Reference: https://refactoring.guru/design-patterns/prototype
