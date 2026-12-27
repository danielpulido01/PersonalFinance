---
name: pattern-adapter
description: Implement the Adapter pattern (make an incompatible class, library or API fit the interface your code expects). Use when asked for Adapter or a wrapper around a third-party or legacy interface.
---

# Adapter

Wrap something whose interface does not fit and translate calls, data and errors into the interface your code already uses.

## Use it when
- A third-party, legacy or external API does the job but has the wrong shape.
- Several sources must look the same to one consumer.
- You want vendor types kept out of the domain.

## Prefer something simpler when
- You own both sides: change the interface.
- One call site and one conversion: write a function.
- You are simplifying a whole subsystem: use `pattern-facade`. Same interface plus extra behaviour: use `pattern-decorator`.

## Steps
1. Write the target interface from the *consumer's* needs, not from the vendor's method list.
2. Create an adapter that holds the adaptee (composition, not inheritance).
3. For each method, convert the arguments, delegate, then convert the result.
4. Translate units, time zones, identifiers, missing values and exceptions. Most adapter bugs are here.
5. Point consumers at the interface and construct the adapter at the wiring point.

## Example
```python
from datetime import date
from decimal import Decimal
from typing import Protocol


class RateUnavailableError(Exception):
    pass


class RateSource(Protocol):
    def rate(self, base: str, quote: str, day: date) -> Decimal: ...


class VendorClient:
    """Third-party: ISO strings in, cents out, KeyError when missing."""

    def lookup(self, symbol: str, iso_day: str) -> dict[str, str]:
        return {"USDCRC|2026-01-02": {"value_cents": "51025"}}[f"{symbol}|{iso_day}"]


class VendorRateAdapter:
    def __init__(self, client: VendorClient) -> None:
        self._client = client

    def rate(self, base: str, quote: str, day: date) -> Decimal:
        try:
            raw = self._client.lookup(f"{base}{quote}", day.isoformat())
        except KeyError as exc:
            raise RateUnavailableError(f"{base}/{quote} on {day}") from exc
        return Decimal(raw["value_cents"]) / 100


source: RateSource = VendorRateAdapter(VendorClient())
assert source.rate("USD", "CRC", date(2026, 1, 2)) == Decimal("510.25")
try:
    source.rate("USD", "CRC", date(2026, 1, 3))
except RateUnavailableError:
    pass
else:
    raise AssertionError("missing rate must not look like a value")
```

## Pitfalls
- Leaking vendor types or exceptions through the target interface.
- Putting business rules in the adapter. It translates and nothing else.
- Turning a missing value into zero or an empty default.

## Done when
- Only the adapter module imports the vendor library.
- Tests cover normal conversion, missing data and each translated error, using a stubbed adaptee.

## In this repo
`ImportAdapter` in `backend/app/ingestion/contracts.py` is the target interface, with implementations in `backend/app/ingestion/adapters/`. A new file format belongs there.

Reference: https://refactoring.guru/design-patterns/adapter
