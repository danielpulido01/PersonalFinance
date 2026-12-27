"""HTTP responses for the domain errors that are not :class:`~app.core.errors.AppError`.

The convention:

* An exception that only ever surfaces over HTTP subclasses ``AppError`` and carries its own
  status, code and message. Routes do not catch it.
* An exception shared with the worker or the command line stays a plain exception and gets one
  row in :data:`ERROR_RESPONSES`. Routes do not catch it either. It must not become an
  ``AppError``: ``import.parse`` treats every ``AppError`` as a permanent failure, so the job
  would stop being retried.
* A route catches an exception only when its answer differs from the table.

Only add an exception class here if every route that can raise it should answer this way. Anything
else is a bug and must stay a 500.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Final

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.core.errors import error_response
from app.research.edgar.client import EdgarConfigError, EdgarError, EdgarUnavailableError
from app.research.edgar.parse import SecPayloadError
from app.research.filings.public_store import PublicStoreLocationError

_SEC_UNEXPECTED = "SEC returned an unexpected response."


@dataclass(frozen=True)
class ErrorRule:
    status: int
    message: str
    #: ``None``: the exception's own ``code``.
    code: str | None = None


#: The most specific class wins, whatever the order here.
ERROR_RESPONSES: Final[Mapping[type[Exception], ErrorRule]] = {
    EdgarConfigError: ErrorRule(
        503, "Set WI_SEC_USER_AGENT (descriptive name with a contact e-mail) to fetch SEC data."
    ),
    EdgarUnavailableError: ErrorRule(503, "SEC is unavailable; try again later."),
    EdgarError: ErrorRule(502, _SEC_UNEXPECTED),
    SecPayloadError: ErrorRule(502, _SEC_UNEXPECTED, code="sec_bad_payload"),
    # The other public store errors mean a missing or corrupt document, not a bad setup.
    PublicStoreLocationError: ErrorRule(503, "The public document store is misconfigured."),
}


def _handler(rule: ErrorRule) -> Callable[[Request, Exception], Awaitable[JSONResponse]]:
    async def handle(request: Request, exc: Exception) -> JSONResponse:
        code = rule.code or exc.code  # type: ignore[attr-defined]
        return error_response(request, rule.status, code, rule.message)

    return handle


def register_domain_errors(app: FastAPI) -> None:
    for error, rule in ERROR_RESPONSES.items():
        app.add_exception_handler(error, _handler(rule))
