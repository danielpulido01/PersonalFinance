"""CIK normalization and SEC source URLs.

CIK is the issuer identity (zero-padded to 10 digits); tickers are mutable metadata.
"""

from __future__ import annotations

import re

from app.core.errors import AppError

DATA_HOST = "data.sec.gov"
WWW_HOST = "www.sec.gov"
#: The only hosts the EDGAR client may contact (egress allowlist, blueprint section 9).
ALLOWED_HOSTS: frozenset[str] = frozenset({DATA_HOST, WWW_HOST})

COMPANY_TICKERS_URL = f"https://{WWW_HOST}/files/company_tickers.json"

_CIK_RE = re.compile(r"^(?:CIK)?0*([0-9]{1,10})$", re.IGNORECASE)
_ACCESSION_RE = re.compile(r"^[0-9]{10}-[0-9]{2}-[0-9]{6}$")
_TICKER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.\-]{0,15}$")


class InvalidCikError(ValueError):
    """The value is not a CIK (1-10 digits, optional ``CIK`` prefix and leading zeros)."""


class InvalidTickerError(AppError):
    def __init__(self) -> None:
        super().__init__(
            "invalid_ticker", "The ticker is invalid.", status_code=422, field="ticker"
        )


def normalize_cik(value: str | int) -> str:
    """Return the 10-digit zero-padded CIK (``"320193"`` / ``"CIK320193"`` -> ``"0000320193"``)."""
    text = str(value).strip()
    match = _CIK_RE.match(text)
    if match is None or int(match.group(1)) == 0:
        raise InvalidCikError("invalid_cik")
    return f"{int(match.group(1)):010d}"


def normalize_ticker(value: str) -> str:
    text = value.strip().upper()
    if not _TICKER_RE.match(text):
        raise InvalidTickerError
    return text


def is_accession(value: str) -> bool:
    return bool(_ACCESSION_RE.match(value))


def submissions_url(cik: str) -> str:
    return f"https://{DATA_HOST}/submissions/CIK{normalize_cik(cik)}.json"


def companyfacts_url(cik: str) -> str:
    return f"https://{DATA_HOST}/api/xbrl/companyfacts/CIK{normalize_cik(cik)}.json"


def filing_url(cik: str, accession: str, primary_document: str | None) -> str:
    """Archive URL of the filing's primary document, or of its index page when unknown."""
    folder = f"https://{WWW_HOST}/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}"
    if primary_document and "/" not in primary_document and ".." not in primary_document:
        return f"{folder}/{primary_document}"
    return f"{folder}/{accession}-index.htm"
