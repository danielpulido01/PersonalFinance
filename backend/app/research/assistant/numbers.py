"""Find quantities in claim text and check them against computed/reported values.

Used to reject ungrounded quantitative claims. Years, ISO dates, form names (10-K), item
numbers, accession numbers and CIKs are not quantities. A written number matches a value when
the value, expressed at the written scale (thousand/million/billion, percent) and rounded to
the written number of decimals, equals it, and the relative difference is at most 5 %.

Sign: a number written with an explicit minus ("-25.00%") matches only a negative value. A
negative value may be written either with a minus or as its unsigned magnitude, because the
direction is often carried by words ("a net loss of 5,000,000", "decreased by 25.00%").
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, ROUND_HALF_UP, Decimal, InvalidOperation

from app.core.money import DECIMAL_CONTEXT

MAX_RELATIVE_ERROR = Decimal("0.05")

_SCALES: dict[str, Decimal] = {
    "thousand": Decimal(10) ** 3,
    "k": Decimal(10) ** 3,
    "million": Decimal(10) ** 6,
    "mm": Decimal(10) ** 6,
    "m": Decimal(10) ** 6,
    "billion": Decimal(10) ** 9,
    "bn": Decimal(10) ** 9,
    "b": Decimal(10) ** 9,
    "trillion": Decimal(10) ** 12,
    "tn": Decimal(10) ** 12,
}

_NOT_QUANTITIES = re.compile(
    r"\b\d{4}-\d{2}-\d{2}\b"  # ISO dates
    r"|\b\d{10}-\d{2}-\d{6}\b"  # accession numbers
    r"|\b\d+-[A-Z](?:/A)?\b"  # form names: 10-K, 10-Q/A, 8-K
    r"|(?i:\bitem\s+\d+[a-z]?\b)"
    r"|(?i:\bpart\s+[ivx]+\b)"
    r"|(?i:\bcik\s*\d+\b)"
    r"|\b\d{10}\b"  # zero-padded CIKs
    r"|(?i:\b(?:fy|q[1-4]|h[12])\s?'?\d{2,4}\b)"
    r"|(?i:\b(?:january|february|march|april|may|june|july|august|september|october|"
    r"november|december|jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)\.?\s+\d{1,2}\b)"
)
_NUMBER = re.compile(
    r"(?<![\w.])(?P<sign>[-\u2212])?\$?\s?"
    r"(?P<int>\d{1,3}(?:,\d{3})+|\d+)(?P<frac>\.\d+)?"
    r"(?:\s?(?P<pct>%|percent\b|per\s?cent\b)"
    r"|\s?(?P<scale>thousand|million|billion|trillion|bn|tn|mm|k|m|b)\b)?",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Quantity:
    text: str
    mantissa: Decimal
    decimals: int
    scale: Decimal
    percent: bool
    negative: bool = False

    @property
    def value(self) -> Decimal:
        return DECIMAL_CONTEXT.multiply(self.mantissa, self.scale)


def extract_quantities(text: str) -> list[Quantity]:
    cleaned = _NOT_QUANTITIES.sub(" ", text)
    found: list[Quantity] = []
    for m in _NUMBER.finditer(cleaned):
        integer = m.group("int").replace(",", "")
        frac = m.group("frac") or ""
        scale_word = (m.group("scale") or "").lower()
        percent = m.group("pct") is not None
        try:
            mantissa = Decimal(integer + frac)
        except InvalidOperation:  # pragma: no cover - regex guarantees digits
            continue
        is_year = (
            not frac
            and not percent
            and not scale_word
            and "," not in m.group("int")
            and 1900 <= mantissa <= 2100
        )
        if is_year:
            continue
        found.append(
            Quantity(
                text=m.group(0).strip(),
                mantissa=mantissa,
                decimals=len(frac) - 1 if frac else 0,
                scale=_SCALES.get(scale_word, Decimal(1)),
                percent=percent,
                negative=m.group("sign") is not None,
            )
        )
    return found


def matches(quantity: Quantity, value: Decimal) -> bool:
    """Whether ``quantity`` (as written) is a faithful rendering of ``value``."""
    target = abs(value)
    if target == 0:
        return quantity.mantissa == 0
    if quantity.negative and value > 0:
        return False
    exponent = Decimal(1).scaleb(-quantity.decimals)
    scaled = DECIMAL_CONTEXT.divide(target, quantity.scale)
    rounded = {
        scaled.quantize(exponent, rounding=mode, context=DECIMAL_CONTEXT)
        for mode in (ROUND_HALF_EVEN, ROUND_HALF_UP)
    }
    if quantity.mantissa not in rounded:
        return False
    error = DECIMAL_CONTEXT.divide(abs(quantity.value - target), target)
    return error <= MAX_RELATIVE_ERROR


def unsupported_quantities(text: str, values: list[Decimal], percents: list[Decimal]) -> list[str]:
    """Quantities in ``text`` that match none of the allowed values (percent vs absolute)."""
    bad: list[str] = []
    for q in extract_quantities(text):
        pool = percents if q.percent else values
        if not any(matches(q, v) for v in pool):
            bad.append(q.text)
    return bad
