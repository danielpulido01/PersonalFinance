"""Redaction of research questions before they are stored or sent to a model.

Research runs are public-only: questions classified as private are not stored at all, and
every stored/sent question has e-mail addresses, long digit sequences (card/account-like
numbers; SEC accession numbers are kept) and configured secrets masked.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from app.core.redaction import redact_text

PRIVATE_PLACEHOLDER = "[private question not stored]"
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_ACCESSION_RE = re.compile(r"^\d{10}-\d{2}-\d{6}$")
_LONG_NUMBER_RE = re.compile(r"(?<![\w-])\d(?:[ -]?\d){10,22}(?![\w-])")


def _mask_number(match: re.Match[str]) -> str:
    text = match.group(0)
    return text if _ACCESSION_RE.match(text) else "[number]"


def redact_question(question: str, secrets: Iterable[str] = ()) -> str:
    text = redact_text(" ".join(question.split()), secrets)
    text = _EMAIL_RE.sub("[email]", text)
    return _LONG_NUMBER_RE.sub(_mask_number, text)
