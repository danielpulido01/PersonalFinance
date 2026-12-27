---
name: pattern-factory-method
description: Implement the Factory Method pattern (a base workflow lets subclasses decide which product it creates). Use when asked for Factory Method, or when shared code is tied to one concrete class it instantiates.
---

# Factory Method

A creator class owns a workflow that needs a product, but delegates constructing that product to one overridable method. The workflow only knows the product's interface.

## Use it when
- A shared workflow is identical across variants except for *which object* it creates.
- You ship a base class or framework and others must plug in their own product type.

## Prefer something simpler when
- There is no shared workflow, only "pick a class from a value": write a plain function (`adapter_for(fmt)`) or a dict of constructors.
- The creator needs no other variation: pass a `Callable[[], Product]` into it. In Python this replaces most Factory Methods without subclassing.
- Several related products must match each other: use `pattern-abstract-factory`.

## Steps
1. Define the product interface with only the methods the workflow calls.
2. Make every concrete product satisfy it.
3. In the creator, replace each `ConcreteProduct(...)` with a call to one factory method whose return type is the interface.
4. Make the method abstract, or give it a sensible default product.
5. Move each construction branch into a creator subclass and delete the old conditional.

## Example
```python
from abc import ABC, abstractmethod
from typing import Protocol


class Exporter(Protocol):
    def render(self, rows: list[dict[str, str]]) -> str: ...


class CsvExporter:
    def render(self, rows: list[dict[str, str]]) -> str:
        return "\n".join(",".join(row.values()) for row in rows)


class TextExporter:
    def render(self, rows: list[dict[str, str]]) -> str:
        return "\n".join(" ".join(f"{k}={v}" for k, v in row.items()) for row in rows)


class ReportJob(ABC):
    """Creator: owns the workflow, not the exporter type."""

    def run(self, rows: list[dict[str, str]]) -> str:
        if not rows:
            return ""
        return self.create_exporter().render(rows)

    @abstractmethod
    def create_exporter(self) -> Exporter: ...


class CsvReportJob(ReportJob):
    def create_exporter(self) -> Exporter:
        return CsvExporter()


class TextReportJob(ReportJob):
    def create_exporter(self) -> Exporter:
        return TextExporter()


rows = [{"id": "1", "total": "9.50"}]
assert CsvReportJob().run(rows) == "1,9.50"
assert TextReportJob().run(rows) == "id=1 total=9.50"
```

## Pitfalls
- Calling the factory method from `__init__`: the subclass may not be initialised yet.
- Returning a concrete type from the method, which lets callers depend on it again.
- A subclass per product with no other behaviour; that is the cue to pass a callable.

## Done when
- The workflow names no concrete product.
- A new product needs a new product and creator, with no edit to the base workflow.
- A test runs the workflow with a fake product.

## In this repo
`backend/app/ingestion/adapters/__init__.py` (`adapter_for`) is the simpler factory *function*. Extend it rather than introducing creator subclasses.

Reference: https://refactoring.guru/design-patterns/factory-method
