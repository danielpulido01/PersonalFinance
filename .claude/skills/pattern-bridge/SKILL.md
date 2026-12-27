---
name: pattern-bridge
description: Implement the Bridge pattern (split one class hierarchy into two that vary independently). Use when asked for Bridge, or when subclasses multiply as combinations such as PdfInvoice, HtmlInvoice, PdfReceipt.
---

# Bridge

Split a class that varies along two independent dimensions into an abstraction that *holds* an implementation. M x N subclasses become M + N classes.

## Use it when
- Class names combine two ideas and adding one variant means adding several classes.
- High-level logic and the platform or back end beneath it must evolve separately.

## Prefer something simpler when
- Only one dimension varies: use `pattern-strategy`.
- The two sides already exist and merely mismatch: use `pattern-adapter`.
- The second dimension is hypothetical: wait for a real second variant.

## Steps
1. Name the two dimensions. Check that every combination makes sense; if not, they are not independent.
2. Choose the abstraction (what callers use) and the implementation (the primitives it relies on).
3. Define the implementation interface as small primitives, not copies of the high-level operations.
4. Give the abstraction a reference to the implementation, passed to its constructor.
5. Express high-level operations through the primitives, then collapse the combined subclasses.

## Example
```python
from abc import ABC, abstractmethod
from decimal import Decimal
from typing import Protocol


class Renderer(Protocol):
    """Implementation side: primitives only."""

    def heading(self, text: str) -> str: ...

    def field(self, name: str, value: str) -> str: ...


class TextRenderer:
    def heading(self, text: str) -> str:
        return text.upper()

    def field(self, name: str, value: str) -> str:
        return f"{name}: {value}"


class MarkdownRenderer:
    def heading(self, text: str) -> str:
        return f"# {text}"

    def field(self, name: str, value: str) -> str:
        return f"- **{name}** {value}"


class Document(ABC):
    """Abstraction side: decides what is shown."""

    def __init__(self, renderer: Renderer) -> None:
        self._out = renderer

    @abstractmethod
    def render(self) -> str: ...


class Invoice(Document):
    def __init__(self, renderer: Renderer, total: Decimal) -> None:
        super().__init__(renderer)
        self._total = total

    def render(self) -> str:
        return "\n".join([self._out.heading("Invoice"), self._out.field("Total", str(self._total))])


class Receipt(Document):
    def render(self) -> str:
        return self._out.heading("Receipt")


assert Invoice(TextRenderer(), Decimal("9.50")).render() == "INVOICE\nTotal: 9.50"
assert Invoice(MarkdownRenderer(), Decimal("9.50")).render() == "# Invoice\n- **Total** 9.50"
assert Receipt(MarkdownRenderer()).render() == "# Receipt"
```

## Pitfalls
- An implementation interface that knows the abstraction (`render_invoice`) couples the sides again.
- `isinstance` checks on the implementation show that a primitive is missing.

## Done when
- A new variant on either side adds one class and edits none on the other.
- Each side is tested alone, plus one test of a real combination.

Reference: https://refactoring.guru/design-patterns/bridge
