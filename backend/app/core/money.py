"""Exact decimal money helpers and Pydantic types.

Policy (documented in one place; WI-10/WI-16 calculation docs refer here):

* Money, quantities, prices and rates are :class:`decimal.Decimal`; ``float`` input is
  rejected everywhere (binary floats cannot represent most decimal amounts exactly).
* NaN and +/-Infinity are rejected.
* Storage precision: money ``NUMERIC(24,8)`` (8 dp, 16 integer digits); quantities, prices and
  rates ``NUMERIC(28,12)`` (12 dp, 16 integer digits). Values that do not fit exactly are
  rejected rather than silently rounded (:func:`to_storage_money`, :func:`to_storage_rate`).
* Intermediate calculations keep full precision (context precision 38, see ``DECIMAL_CONTEXT``).
* Rounding happens once, at the final presentation step, to 2 decimal places by default with
  ``ROUND_HALF_EVEN`` (banker's rounding; unbiased over many values): :func:`round_presentation`.
  Any rounding difference inside a journal entry must be an explicit rounding posting.
* API boundaries serialize decimals as plain strings (no exponent): :func:`decimal_to_str`.
"""

from __future__ import annotations

import decimal
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from typing import Annotated, Any, Final

from pydantic import BeforeValidator, PlainSerializer, StringConstraints, WithJsonSchema

MONEY_SCALE: Final = 8
MONEY_INTEGER_DIGITS: Final = 16
QUANTITY_SCALE: Final = 12
RATE_SCALE: Final = 12
RATE_INTEGER_DIGITS: Final = 16
PRESENTATION_SCALE: Final = 2
PRESENTATION_ROUNDING: Final = ROUND_HALF_EVEN

#: Context for intermediate arithmetic: enough precision for NUMERIC(28,12) products.
DECIMAL_CONTEXT: Final = decimal.Context(
    prec=38, rounding=ROUND_HALF_EVEN, traps=[InvalidOperation, decimal.DivisionByZero]
)

SUPPORTED_CURRENCIES: Final[frozenset[str]] = frozenset({"USD", "CRC"})


class MoneyError(ValueError):
    """Raised for non-finite, float, malformed or out-of-range decimal values."""


def to_decimal(value: object) -> Decimal:
    """Convert ``Decimal``/``int``/``str`` to a finite ``Decimal``. Floats and bools are rejected.

    Strings are parsed exactly (``"1.10"`` keeps its scale); surrounding whitespace is ignored.
    Locale-specific formats (comma decimals, thousands separators) must be normalized by the
    caller (import profiles) before calling this.
    """
    if isinstance(value, bool | float):
        raise MoneyError("float_not_allowed" if isinstance(value, float) else "invalid_decimal")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int):
        result = Decimal(value)
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise MoneyError("invalid_decimal")
        try:
            result = Decimal(stripped)
        except InvalidOperation as exc:
            raise MoneyError("invalid_decimal") from exc
    else:
        raise MoneyError("invalid_decimal")
    if not result.is_finite():
        raise MoneyError("non_finite_decimal")
    return result


def _fit_exact(value: Decimal, scale: int, integer_digits: int) -> Decimal:
    value = to_decimal(value)
    quantum = Decimal(1).scaleb(-scale)
    try:
        quantized = value.quantize(quantum, context=DECIMAL_CONTEXT)
    except InvalidOperation as exc:
        raise MoneyError("decimal_out_of_range") from exc
    if quantized != value:
        raise MoneyError("too_many_decimal_places")
    if abs(quantized) >= Decimal(10) ** integer_digits:
        raise MoneyError("decimal_out_of_range")
    return value  # exact; keeps the caller's scale (the DB pads to the column scale)


def to_storage_money(value: object) -> Decimal:
    """Validate that the value fits ``NUMERIC(24,8)`` exactly; raises instead of rounding."""
    return _fit_exact(to_decimal(value), MONEY_SCALE, MONEY_INTEGER_DIGITS)


def to_storage_quantity(value: object) -> Decimal:
    """Validate that the value fits ``NUMERIC(28,12)`` exactly; raises instead of rounding."""
    return _fit_exact(to_decimal(value), QUANTITY_SCALE, RATE_INTEGER_DIGITS)


def to_storage_rate(value: object) -> Decimal:
    """Exact positive rate/price at ``NUMERIC(28,12)`` scale."""
    rate = _fit_exact(to_decimal(value), RATE_SCALE, RATE_INTEGER_DIGITS)
    if rate <= 0:
        raise MoneyError("rate_not_positive")
    return rate


def round_presentation(value: Decimal, places: int = PRESENTATION_SCALE) -> Decimal:
    """Final presentation rounding (``ROUND_HALF_EVEN``). Use only at the output edge."""
    value = to_decimal(value)
    rounded = value.quantize(
        Decimal(1).scaleb(-places), rounding=PRESENTATION_ROUNDING, context=DECIMAL_CONTEXT
    )
    return rounded + Decimal(0) if rounded.is_zero() else rounded  # normalize -0.00 to 0.00


def decimal_to_str(value: Decimal) -> str:
    """Plain (non-exponent) string, preserving scale; ``-0`` becomes ``0``."""
    value = to_decimal(value)
    if value.is_zero():
        value = value.copy_abs()
    return format(value, "f")


def _validate_decimal(value: Any) -> Decimal:
    return to_decimal(value)


_DECIMAL_PATTERN = r"^-?\d+(\.\d+)?$"
_DECIMAL_JSON_SCHEMA = WithJsonSchema(
    {"type": "string", "pattern": _DECIMAL_PATTERN, "examples": ["1234.56"]}
)
_SERIALIZE = PlainSerializer(decimal_to_str, return_type=str)

#: Any finite decimal; accepts str/int/Decimal input (never float), serializes as a string.
DecimalStr = Annotated[
    Decimal, BeforeValidator(_validate_decimal), _SERIALIZE, _DECIMAL_JSON_SCHEMA
]
#: Money at storage precision (<= 8 dp, 16 integer digits).
MoneyStr = Annotated[Decimal, BeforeValidator(to_storage_money), _SERIALIZE, _DECIMAL_JSON_SCHEMA]
#: Quantity at storage precision (<= 12 dp).
QuantityStr = Annotated[
    Decimal, BeforeValidator(to_storage_quantity), _SERIALIZE, _DECIMAL_JSON_SCHEMA
]
#: Strictly positive rate/price at storage precision (<= 12 dp).
RateStr = Annotated[Decimal, BeforeValidator(to_storage_rate), _SERIALIZE, _DECIMAL_JSON_SCHEMA]

#: ISO 4217 alphabetic code (format only; existence is enforced by ``market.currency``).
CurrencyCode = Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$", min_length=3, max_length=3)]
