"""Deterministic row fingerprint (blueprint section 4, step 4).

``fingerprint = sha256(json([version, account, booked_date, amount, currency, description,
reference]))`` where the amount is the exact decimal with insignificant trailing zeros removed
(``10.50`` == ``10.5``), the description is :func:`normalize_description` and the reference is
trimmed (empty == absent). A matching fingerprint is *not* proof of a duplicate: legitimate
repeated identical rows get a higher ``occurrence`` in ``private.source_event`` (WI-05).
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import date
from decimal import Decimal

from app.core.money import decimal_to_str, to_decimal
from app.ingestion.parsing import normalize_description

FINGERPRINT_VERSION = "fp1"


def canonical_amount(amount: Decimal) -> str:
    value = to_decimal(amount)
    if value.is_zero():
        return "0"
    return decimal_to_str(value.normalize())


def row_fingerprint(
    *,
    account_id: uuid.UUID | str,
    booked_date: date,
    amount: Decimal,
    currency: str,
    description: str,
    reference: str | None = None,
) -> str:
    """64-char lowercase hex SHA-256, stable across processes, platforms and file formats."""
    payload = [
        FINGERPRINT_VERSION,
        str(account_id),
        booked_date.isoformat(),
        canonical_amount(amount),
        currency.strip().upper(),
        normalize_description(description),
        (reference or "").strip(),
    ]
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
