---
name: pattern-abstract-factory
description: Implement the Abstract Factory pattern (create matching families of related objects). Use when asked for Abstract Factory, or when several objects must all come from the same variant, vendor or theme and must never be mixed.
---

# Abstract Factory

One factory object creates a whole set of related products. Choosing the factory once guarantees that everything created belongs to the same family.

## Use it when
- Two or more product kinds vary together (client + parser per vendor; button + dialog per theme).
- Mixing products from different families is a bug you want to make impossible.

## Prefer something simpler when
- Only one product kind varies: use a factory function or `pattern-factory-method`.
- The family is created once at startup: a frozen dataclass holding the ready-made objects is enough.
- The difficulty is many options on one object: use `pattern-builder`.

## Steps
1. Draw a grid of product kinds against families. If any cell is empty or meaningless, the pattern does not fit.
2. Define an interface per product kind.
3. Define the factory interface with one creation method per kind, returning those interfaces.
4. Write one factory per family.
5. Select the factory in exactly one place (composition root or configuration) and inject it.
6. Replace direct constructor calls in client code with factory calls.

## Example
```python
from decimal import Decimal
from typing import Protocol


class Signer(Protocol):
    def sign(self, payload: str) -> str: ...


class Parser(Protocol):
    def amount(self, body: str) -> Decimal: ...


class GatewayFactory(Protocol):
    def signer(self) -> Signer: ...

    def parser(self) -> Parser: ...


class AcmeSigner:
    def sign(self, payload: str) -> str:
        return f"acme:{payload}"


class AcmeParser:
    def amount(self, body: str) -> Decimal:
        return Decimal(body.removeprefix("amt="))


class AcmeFactory:
    def signer(self) -> Signer:
        return AcmeSigner()

    def parser(self) -> Parser:
        return AcmeParser()


class ZenSigner:
    def sign(self, payload: str) -> str:
        return f"zen:{payload}"


class ZenParser:
    """Zen reports integer cents."""

    def amount(self, body: str) -> Decimal:
        return Decimal(body) / 100


class ZenFactory:
    def signer(self) -> Signer:
        return ZenSigner()

    def parser(self) -> Parser:
        return ZenParser()


class Checkout:
    def __init__(self, factory: GatewayFactory) -> None:
        self._signer = factory.signer()
        self._parser = factory.parser()

    def settle(self, order: str, response: str) -> tuple[str, Decimal]:
        return self._signer.sign(order), self._parser.amount(response)


assert Checkout(AcmeFactory()).settle("o1", "amt=12.50") == ("acme:o1", Decimal("12.50"))
assert Checkout(ZenFactory()).settle("o1", "1250") == ("zen:o1", Decimal("12.50"))
```

## Pitfalls
- Adding a product *kind* touches every factory. If kinds change more often than families, choose another design.
- Clients that check which factory they hold, or build a product directly, lose the guarantee.

## Done when
- The family is chosen in one place, and client code names no concrete product or factory.
- One contract test suite runs against every factory.

Reference: https://refactoring.guru/design-patterns/abstract-factory
