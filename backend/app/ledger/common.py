"""Reason codes and errors shared by the ledger write modules."""

from __future__ import annotations

import re

from app.ledger.domain import LedgerError

_REASON_CODE = re.compile(r"^[a-z0-9_]{1,64}$")


def _conflict(code: str, message: str) -> LedgerError:
    return LedgerError(code, message, status_code=409)


def _not_found(message: str = "The journal entry was not found.") -> LedgerError:
    return LedgerError("not_found", message, status_code=404)


def check_reason_code(reason_code: str) -> str:
    """Audit reason codes are short slugs (never free text, so never PII)."""
    if not _REASON_CODE.fullmatch(reason_code):
        raise LedgerError(
            "invalid_reason_code",
            "Reason code must be a short lowercase slug.",
            field="reason_code",
        )
    return reason_code
