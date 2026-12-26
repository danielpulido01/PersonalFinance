"""Structured logging setup.

Logs are JSON lines (or plain text when ``WI_LOG_JSON=false``) carrying the current request or
job id. Never log secrets, query strings, request bodies or private financial values: log codes,
counts, timestamps and opaque ids only.
"""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import Iterable
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

from app.core.redaction import RedactionFilter

_UVICORN_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.asgi")

request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)

# Attributes present on every LogRecord; anything else passed via ``extra=`` is emitted.
# ``color_message`` is uvicorn's ANSI-colored duplicate of the message.
_RESERVED = frozenset(vars(logging.makeLogRecord({})).keys()) | {
    "message",
    "asctime",
    "color_message",
}


class _ContextFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "request_id"):
            record.request_id = request_id_var.get()
        return True


class JsonFormatter(logging.Formatter):
    """Render records as single-line JSON objects."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key, value in record.__dict__.items():
            if key not in _RESERVED and not key.startswith("_") and value is not None:
                payload[key] = value
        if record.exc_info and record.exc_info[0] is not None:
            # Exception type only: messages/tracebacks may contain private values.
            payload["exc_type"] = record.exc_info[0].__name__
        return json.dumps(payload, default=str, separators=(",", ":"))


class TextFormatter(logging.Formatter):
    def __init__(self) -> None:
        super().__init__("%(asctime)s %(levelname)s %(name)s [%(request_id)s] %(message)s")

    def format(self, record: logging.LogRecord) -> str:
        # Same policy as JsonFormatter: exception type only, never message, traceback or stack.
        exc_type = record.exc_info[0] if record.exc_info else None
        sanitized = logging.makeLogRecord(record.__dict__)
        sanitized.exc_info = None
        sanitized.exc_text = None
        sanitized.stack_info = None
        line = super().format(sanitized)
        if exc_type is not None:
            line = f"{line} exc_type={exc_type.__name__}"
        return line


def configure_logging(
    level: str = "INFO", *, json_output: bool = True, secrets: Iterable[str] = ()
) -> None:
    """Configure the root logger once (idempotent: replaces previously installed handlers).

    Every record passes a :class:`RedactionFilter` (secret query params, auth headers and the
    given secret literals are masked) before formatting.
    """
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter() if json_output else TextFormatter())
    handler.addFilter(_ContextFilter())
    handler.addFilter(RedactionFilter(secrets))

    root = logging.getLogger()
    for existing in list(root.handlers):
        if getattr(existing, "_wi_handler", False):
            root.removeHandler(existing)
    handler._wi_handler = True  # type: ignore[attr-defined]
    root.addHandler(handler)
    root.setLevel(level)
    # uvicorn installs its own handlers on these loggers, and they print full tracebacks (with
    # exception messages that may hold private values) for errors re-raised by Starlette's
    # ServerErrorMiddleware. Route them through the WI handler so the type-only policy applies.
    for name in _UVICORN_LOGGERS:
        uv_logger = logging.getLogger(name)
        for existing in list(uv_logger.handlers):
            uv_logger.removeHandler(existing)
        uv_logger.propagate = True
    # uvicorn's access log includes query strings; we emit our own sanitized access log instead.
    logging.getLogger("uvicorn.access").disabled = True
