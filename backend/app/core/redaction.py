"""Secret redaction for logs, traces and error payloads.

* :func:`redact_text` - masks secret query parameters (``t=``, ``token=``, ``api_key=`` ...),
  ``Authorization``/``Bearer`` credentials, auth cookies and any registered secret literal.
* :func:`redact_url` / :func:`redact_headers` - helpers for HTTP client tracing (e.g. IBKR
  Flex ``t=`` tokens, FRED ``api_key=``).
* :class:`RedactionFilter` - logging filter applying :func:`redact_text` to the message and
  every string ``extra`` field; installed on the WI log handler by ``configure_logging``.
* :func:`register_secret` - add a secret literal loaded at runtime (masked by every filter).
* :func:`settings_secrets` - the literal values of every secret setting (``SecretStr`` fields
  and the database password), registered with the filter at startup.
"""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Iterable, Mapping

from pydantic import SecretStr
from sqlalchemy.engine import make_url

from app.core.config import Settings

REDACTED = "[REDACTED]"

SECRET_QUERY_PARAMS: tuple[str, ...] = (
    "t",
    "token",
    "api_key",
    "apikey",
    "access_token",
    "refresh_token",
    "client_secret",
    "password",
    "secret",
    "signature",
    "wi_session",
    "wi_csrf",
)
SENSITIVE_HEADERS = frozenset(
    {"authorization", "proxy-authorization", "cookie", "set-cookie", "x-csrf-token", "x-api-key"}
)
# Shorter literals are too likely to collide with ordinary text to be masked globally.
MIN_SECRET_LENGTH = 6

_PARAM_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])(" + "|".join(SECRET_QUERY_PARAMS) + r")=([^&\s#;'\",}]+)"
)
_AUTH_HEADER_RE = re.compile(
    r"(?i)\b((?:proxy-)?authorization[\"']?\s*[:=]\s*[\"']?)([^\"'\r\n,}]+)"
)
_BEARER_RE = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]+")

_STANDARD_RECORD_ATTRS = frozenset(vars(logging.makeLogRecord({})).keys()) | {"message"}

# Secret literals loaded at runtime (e.g. an IBKR Flex token read from a file), masked by every
# RedactionFilter in the process in addition to its own secrets.
_registered_secrets: set[str] = set()
_registry_lock = threading.Lock()


def register_secret(value: str) -> None:
    """Mask ``value`` in every log record from now on (process-wide; short values ignored)."""
    if len(value) >= MIN_SECRET_LENGTH:
        with _registry_lock:
            _registered_secrets.add(value)


def registered_secrets() -> frozenset[str]:
    with _registry_lock:
        return frozenset(_registered_secrets)


def redact_text(text: str, secrets: Iterable[str] = ()) -> str:
    for secret in sorted(secrets, key=len, reverse=True):
        if len(secret) >= MIN_SECRET_LENGTH:
            text = text.replace(secret, REDACTED)
    text = _AUTH_HEADER_RE.sub(lambda m: f"{m.group(1)}{REDACTED}", text)
    text = _BEARER_RE.sub(lambda m: f"{m.group(1)} {REDACTED}", text)
    return _PARAM_RE.sub(lambda m: f"{m.group(1)}={REDACTED}", text)


def redact_url(url: str) -> str:
    """Mask secret query parameter values (and userinfo passwords) in a URL."""
    url = re.sub(r"(?<=://)([^/@:\s]+):([^/@\s]+)@", rf"\1:{REDACTED}@", url)
    return _PARAM_RE.sub(lambda m: f"{m.group(1)}={REDACTED}", url)


def redact_headers(headers: Mapping[str, str]) -> dict[str, str]:
    return {k: (REDACTED if k.lower() in SENSITIVE_HEADERS else v) for k, v in headers.items()}


def settings_secrets(settings: Settings) -> frozenset[str]:
    values: set[str] = set()
    for name in type(settings).model_fields:
        value = getattr(settings, name)
        if isinstance(value, SecretStr):
            values.add(value.get_secret_value())
    try:
        password = make_url(settings.database_url.get_secret_value()).password
    except Exception:  # an unparsable URL just contributes nothing
        password = None
    if password:
        values.add(str(password))
    return frozenset(v for v in values if len(v) >= MIN_SECRET_LENGTH)


class RedactionFilter(logging.Filter):
    """Redact secrets from a record's message and string extras (always lets it through)."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self.secrets = frozenset(secrets)

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # malformed %-args: keep the template only
            message = str(record.msg)
        secrets = self.secrets | registered_secrets()
        record.msg = redact_text(message, secrets)
        record.args = None
        for key, value in list(record.__dict__.items()):
            if key not in _STANDARD_RECORD_ATTRS and isinstance(value, str):
                setattr(record, key, redact_text(value, secrets))
        return True
