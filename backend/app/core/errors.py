"""Consistent, sanitized API error responses.

Every error leaving the API has the shape ``{code, message, field, request_id}``. Messages are
fixed, human-readable strings chosen by the server: user input, exception text, SQL and stack
traces are never echoed back.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.exc import IntegrityError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.middleware import NO_STORE, REQUEST_ID_HEADER

logger = logging.getLogger("app.errors")


class ErrorResponse(BaseModel):
    """Error body returned by every failing API call."""

    code: str
    message: str
    field: str | None = None
    request_id: str | None = None


class AppError(Exception):
    """Raise from domain/application code to return a controlled error response."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 400,
        field: str | None = None,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.field = field


_HTTP_CODES: dict[int, tuple[str, str]] = {
    400: ("bad_request", "The request is invalid."),
    401: ("unauthorized", "Authentication is required."),
    403: ("forbidden", "You do not have access to this resource."),
    404: ("not_found", "The requested resource was not found."),
    405: ("method_not_allowed", "The method is not allowed for this resource."),
    409: ("conflict", "The request conflicts with the current state."),
    413: ("payload_too_large", "The request payload is too large."),
    415: ("unsupported_media_type", "The media type is not supported."),
    422: ("validation_error", "The request failed validation."),
    429: ("rate_limited", "Too many requests."),
}

#: OpenAPI descriptions used by :func:`error_responses`.
_DESCRIPTIONS: dict[int, str] = {404: "Not found", 409: "Conflict"}


def error_responses(*statuses: int | tuple[int, str]) -> dict[int | str, dict[str, Any]]:
    """The ``responses=`` of a route: ``error_responses(404, (409, "Watchlist constraint"))``.

    A bare status gets a general description.
    """
    described = [s if isinstance(s, tuple) else (s, _DESCRIPTIONS[s]) for s in statuses]
    return {s: {"model": ErrorResponse, "description": text} for s, text in described}


def _request_id(request: Request) -> str | None:
    value = getattr(request.state, "request_id", None)
    return value if isinstance(value, str) else None


def error_response(
    request: Request,
    status_code: int,
    code: str,
    message: str,
    field: str | None = None,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    request_id = _request_id(request)
    body = ErrorResponse(code=code, message=message, field=field, request_id=request_id)
    out_headers = {"Cache-Control": NO_STORE, **(headers or {})}
    if request_id:
        out_headers[REQUEST_ID_HEADER] = request_id
    return JSONResponse(body.model_dump(), status_code=status_code, headers=out_headers)


def _field_from_loc(loc: tuple[Any, ...] | list[Any]) -> str | None:
    parts = [str(p) for p in loc if p not in ("body", "query", "path", "header", "cookie")]
    return ".".join(parts) or None


async def _app_error_handler(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, AppError)  # noqa: S101 - registered for AppError only
    return error_response(request, exc.status_code, exc.code, exc.message, exc.field)


async def _http_error_handler(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, StarletteHTTPException)  # noqa: S101
    code, message = _HTTP_CODES.get(exc.status_code, ("http_error", "The request failed."))
    if exc.status_code >= 500:
        code, message = "internal_error", "An unexpected error occurred."
    # Preserve protocol headers (e.g. Allow, WWW-Authenticate) but never the detail text.
    return error_response(request, exc.status_code, code, message, headers=exc.headers)


async def _validation_error_handler(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)  # noqa: S101
    errors = exc.errors()
    field = _field_from_loc(errors[0].get("loc", ())) if errors else None
    return error_response(request, 422, "validation_error", "The request failed validation.", field)


def violated_constraint(exc: IntegrityError) -> str | None:
    """Name of the database constraint that was violated, if the driver reports one."""
    name = getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
    return name if isinstance(name, str) else None


async def _integrity_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """Report a broken ledger rule as 422; any other violation is an unexpected error.

    The ledger triggers (first migration) name their pseudo-constraints ``ledger_*``.
    """
    assert isinstance(exc, IntegrityError)  # noqa: S101 - registered for IntegrityError only
    constraint = violated_constraint(exc)
    if constraint is None or not constraint.startswith("ledger_"):
        raise exc  # reaches the handler for unexpected errors
    # A constraint name is part of the schema, never private data.
    logger.warning(
        "ledger_invariant_violation",
        extra={"constraint": constraint, "request_id": _request_id(request)},
    )
    return error_response(
        request,
        422,
        "ledger_invariant_violation",
        "The database rejected the entry because it breaks a ledger rule.",
    )


async def _unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
    # Log the exception type and request id only: messages may contain private data.
    logger.error(
        "unhandled_exception",
        extra={"exc_type": type(exc).__name__, "request_id": _request_id(request)},
    )
    return error_response(request, 500, "internal_error", "An unexpected error occurred.")


def register_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(AppError, _app_error_handler)
    app.add_exception_handler(StarletteHTTPException, _http_error_handler)
    app.add_exception_handler(RequestValidationError, _validation_error_handler)
    app.add_exception_handler(IntegrityError, _integrity_error_handler)
    app.add_exception_handler(Exception, _unhandled_error_handler)
