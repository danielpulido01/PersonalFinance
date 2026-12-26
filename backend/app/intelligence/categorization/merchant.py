"""Merchant/description normalization (pure).

Descriptions are upper-cased, accent-folded and split into alphabetic tokens. Any token that
contains a digit is dropped, so store numbers, references, IDs and (masked) card numbers can
never be used for matching or shown as a merchant. Generic payment-channel words are removed
from the merchant name but kept as tokens (rules may still match "PAYMENT").
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

_SPLIT = re.compile(r"[^A-Z0-9]+")
_DIGIT = re.compile(r"\d")

#: Channel/noise words that are not part of a merchant name.
NOISE_TOKENS = frozenset(
    {
        "POS",
        "PURCHASE",
        "COMPRA",
        "DEBIT",
        "DEBITO",
        "CREDIT",
        "CARD",
        "TARJETA",
        "TRX",
        "REF",
        "AUTH",
        "ONLINE",
        "WWW",
        "COM",
        "THE",
        "OF",
        "DE",
        "LA",
        "EL",
    }
)
MERCHANT_MAX_TOKENS = 4


@dataclass(frozen=True)
class NormalizedText:
    tokens: tuple[str, ...]
    merchant: str | None

    @property
    def text(self) -> str:
        return " ".join(self.tokens)


def fold(text: str) -> str:
    """Upper-case and strip accents (``Café`` -> ``CAFE``)."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).upper()


def tokenize(text: str | None) -> tuple[str, ...]:
    """Alphabetic tokens of ``text``; tokens containing digits are discarded."""
    if not text:
        return ()
    return tuple(t for t in _SPLIT.split(fold(text)) if t and not _DIGIT.search(t))


def normalize_description(text: str | None) -> NormalizedText:
    tokens = tokenize(text)
    name = [t for t in tokens if t not in NOISE_TOKENS][:MERCHANT_MAX_TOKENS]
    return NormalizedText(tokens=tokens, merchant=" ".join(name) or None)


def contains_phrase(tokens: tuple[str, ...], phrase: tuple[str, ...]) -> bool:
    """True when ``phrase`` occurs as a contiguous token run in ``tokens``."""
    n = len(phrase)
    if n == 0 or n > len(tokens):
        return False
    return any(tokens[i : i + n] == phrase for i in range(len(tokens) - n + 1))
