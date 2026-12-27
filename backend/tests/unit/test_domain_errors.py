"""The table of domain errors that are not ``AppError`` (see ``app/api/errors.py``)."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.errors import ERROR_RESPONSES
from app.backup.errors import BackupError
from app.core.errors import AppError, ErrorResponse, error_responses
from app.core.storage import StorageError
from app.research.edgar.client import EdgarError
from app.research.filings.public_store import PublicBlobCorruptError, PublicStoreError
from app.tabular.errors import ImportFileError


@pytest.mark.parametrize(
    "shared", [StorageError, BackupError, EdgarError, ImportFileError, PublicStoreError]
)
def test_errors_shared_with_the_worker_or_cli_stay_plain(shared: type[Exception]) -> None:
    """``import.parse`` never retries an ``AppError``."""
    assert not issubclass(shared, AppError)


def test_table_holds_only_plain_errors() -> None:
    assert not [e for e in ERROR_RESPONSES if issubclass(e, AppError)]


def test_error_outside_the_table_stays_a_500(app: FastAPI, client: TestClient) -> None:
    """A corrupt document is not the "misconfigured store" of its sibling class."""

    @app.get("/api/v1/_test/corrupt")
    def corrupt() -> None:
        raise PublicBlobCorruptError

    response = client.get("/api/v1/_test/corrupt")
    assert (response.status_code, response.json()["code"]) == (500, "internal_error")


def test_error_responses() -> None:
    assert error_responses(404, (409, "Watchlist constraint")) == {
        404: {"model": ErrorResponse, "description": "Not found"},
        409: {"model": ErrorResponse, "description": "Watchlist constraint"},
    }
