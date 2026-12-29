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
from types import MappingProxyType
from typing import Final

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.backup.errors import BackupError
from app.core.errors import error_response
from app.core.storage import BlobKeyInvalidError, BlobKeyLocationError, BlobKeyMissingError
from app.research.edgar.client import EdgarConfigError, EdgarError, EdgarUnavailableError
from app.research.edgar.parse import SecPayloadError
from app.research.filings.public_store import PublicStoreLocationError
from app.tabular.errors import FileErrorCode, ImportFileError

_SEC_UNEXPECTED = "SEC returned an unexpected response."


@dataclass(frozen=True)
class ErrorRule:
    status: int
    #: ``None``: the exception's own ``message`` (fixed text chosen by the server).
    message: str | None = None
    #: ``None``: the exception's own ``code``.
    code: str | None = None
    field: str | None = None
    #: Codes answered with another status than ``status``.
    status_by_code: Mapping[str, int] = MappingProxyType({})


_NO_STORAGE = ErrorRule(503, "Encrypted storage is not configured.", code="storage_unavailable")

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
    # Likewise only the setup errors: a missing or undecryptable blob is not listed.
    BlobKeyMissingError: _NO_STORAGE,
    BlobKeyInvalidError: _NO_STORAGE,
    BlobKeyLocationError: _NO_STORAGE,
    BackupError: ErrorRule(409, "Backups are not configured; see the backup guidance."),
    # A rejected statement upload. ``POST /market-data/import`` answers 400 or 415 for the same
    # files (see ``_FILE_STATUS`` in ``app/api/market_data.py``). That is a decision (issue #144):
    # the app shows a rejected file by code and message, which are the same on every upload, so
    # one status for all would change the API without helping the user.
    ImportFileError: ErrorRule(
        422, field="file", status_by_code={FileErrorCode.FILE_TOO_LARGE.value: 413}
    ),
}


def _handler(rule: ErrorRule) -> Callable[[Request, Exception], Awaitable[JSONResponse]]:
    async def handle(request: Request, exc: Exception) -> JSONResponse:
        code = str(rule.code or getattr(exc, "code"))  # noqa: B009 - not on Exception
        message = rule.message or str(getattr(exc, "message"))  # noqa: B009
        status = rule.status_by_code.get(code, rule.status)
        return error_response(request, status, code, message, rule.field)

    return handle


def register_domain_errors(app: FastAPI) -> None:
    for error, rule in ERROR_RESPONSES.items():
        app.add_exception_handler(error, _handler(rule))
