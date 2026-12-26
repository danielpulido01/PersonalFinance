"""SYNTHETIC IBKR Flex Web Service (v3) responses for respx mocks (no network, no real token).

Modeled on the documented ``FlexStatementResponse`` envelopes. The token, query id and
reference codes are invented; statement bodies come from :mod:`tests.support.ibkr_fixtures`.
"""

from __future__ import annotations

from pydantic import SecretStr

from app.ingestion.ibkr_flex_client import FlexCredentials

FAKE_TOKEN = "SYNTHETICFLEXTOKEN0000111122223333"
FAKE_QUERY_ID = "987654"
REFERENCE_CODE = "5550001112"
BASE_URL = "https://ndcdyn.interactivebrokers.com/AccountManagement/FlexWebService"
SEND_URL = f"{BASE_URL}/SendRequest"
GET_URL = f"{BASE_URL}/GetStatement"
HOSTS = ("ndcdyn.interactivebrokers.com", "gdcdyn.interactivebrokers.com")

CREDENTIALS = FlexCredentials(token=SecretStr(FAKE_TOKEN), query_id=SecretStr(FAKE_QUERY_ID))


def _envelope(body: str) -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<FlexStatementResponse timestamp='01 May, 2026 08:30 AM EDT'>\n"
        f"{body}\n</FlexStatementResponse>\n"
    ).encode()


def send_success(reference: str = REFERENCE_CODE) -> bytes:
    # The Url element is ignored by the client (pinned host); an attacker-ish value proves it.
    return _envelope(
        f"<Status>Success</Status>\n<ReferenceCode>{reference}</ReferenceCode>\n"
        "<Url>https://evil.example.com/GetStatement</Url>"
    )


def error(code: str, message: str = "Synthetic error message.") -> bytes:
    status = "Warn" if code == "1019" else "Fail"
    return _envelope(
        f"<Status>{status}</Status>\n<ErrorCode>{code}</ErrorCode>\n"
        f"<ErrorMessage>{message}</ErrorMessage>"
    )


def pending() -> bytes:
    return error("1019", "Statement generation in progress. Please try again shortly.")


def token_expired() -> bytes:
    return error("1012", "Token has expired.")


def token_invalid() -> bytes:
    return error("1015", "Token is invalid.")


def rate_limited() -> bytes:
    return error("1018", "Too many requests have been made from this token.")


def query_invalid() -> bytes:
    return error("1014", "Query is invalid.")


MALFORMED = b"<FlexStatementResponse><Status>Success</Status><ReferenceCode>12"
