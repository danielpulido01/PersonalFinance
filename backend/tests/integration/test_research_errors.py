"""Exact error responses of the public research routes: status, code, message and field.

The same exception can mean different things per route (three "issuer not found" messages), and
"unavailable" is 503 for SEC but 502 for FRED. SEC and FRED are mocked with respx (SYNTHETIC
data, no network).
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx2
import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import delete
from sqlalchemy.orm import Session, sessionmaker

from app.api.research_deps import get_edgar_client_factory, get_fred_client
from app.core.http import RateLimiter
from app.main import create_app
from app.research.edgar import service as edgar_service
from app.research.edgar.cache import MemoryResponseCache
from app.research.edgar.cik import COMPANY_TICKERS_URL, filing_url, submissions_url
from app.research.edgar.client import DEFAULT_RETRY, EdgarClient
from app.research.fred.client import FredClient
from app.research.models import Filing, Issuer, SourceCache, Watchlist
from tests.support import sec_fixtures as fx
from tests.support.api import api_client, client_for, error_of, login_as, make_settings
from tests.support.fred_fixtures import (
    FAKE_KEY,
    FRED,
    bad_key_response,
    rate_limited_response,
    series_payload,
)

pytestmark = pytest.mark.integration

V1 = "/api/v1/research"
UA = "Synthetic Research Test test-owner@example.com"
CIK = fx.WIDGETS_CIK
SEC_DOWN = (503, "sec_unavailable", "SEC is unavailable; try again later.", None)
SEC_ODD = "SEC returned an unexpected response."
NOT_SYNCED = (404, "issuer_not_found", "The issuer has not been synced.", None)
NOT_WATCHED = (409, "not_on_watchlist", "Add the issuer to the watchlist first.", None)
NO_AGENT = (
    503,
    "sec_user_agent_missing",
    "Set WI_SEC_USER_AGENT (descriptive name with a contact e-mail) to fetch SEC data.",
    None,
)


@pytest.fixture(autouse=True)
def _clean(session_factory: sessionmaker[Session]) -> Iterator[None]:
    def wipe() -> None:
        with session_factory() as s, s.begin():
            s.execute(delete(Filing).where(Filing.cik == CIK))
            s.execute(delete(Issuer).where(Issuer.cik == CIK))
            s.execute(delete(Watchlist))
            s.execute(delete(SourceCache))

    wipe()
    yield
    wipe()


@pytest.fixture
def app(postgres_url: str, tmp_path: Path) -> FastAPI:
    settings = make_settings(
        database_url=postgres_url,
        fred_api_key=FAKE_KEY,
        blob_dir=tmp_path / "private",
        public_blob_dir=tmp_path / "public",
    )
    application = create_app(settings)
    login_as(application)

    def fred() -> Iterator[FredClient]:
        with FredClient(settings.fred_api_key, sleep=lambda _s: None) as client:
            yield client

    application.dependency_overrides[get_fred_client] = fred
    application.dependency_overrides[get_edgar_client_factory] = lambda: _edgar
    return application


def _edgar() -> EdgarClient:
    return EdgarClient(
        user_agent=UA,
        cache=MemoryResponseCache(),
        limiter=RateLimiter(1000),
        retry=replace(DEFAULT_RETRY, max_attempts=1),  # no waiting between attempts
    )


@pytest.fixture
def api(app: FastAPI) -> Iterator[TestClient]:
    with client_for(app) as client:
        yield client


def _watch(api: TestClient) -> None:
    assert api.post(f"{V1}/watchlist", json={"cik": CIK}).status_code == 201


def _seed_filing(factory: sessionmaker[Session]) -> str:
    """A synced issuer with one 10-K; returns the document URL."""
    url = filing_url(CIK, fx.W_10K_2023, "syn.htm")
    with factory() as s, s.begin():
        now = edgar_service.utcnow()
        s.add(Issuer(cik=CIK, name="Synthetic Widgets Corp", metadata_={}, fetched_at=now))
        s.flush()
        s.add(
            Filing(
                accession=fx.W_10K_2023,
                cik=CIK,
                form="10-K",
                filed_date=now.date(),
                primary_document="syn.htm",
                source_url=url,
                fetched_at=now,
            )
        )
    return url


def test_watchlist_errors(api: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    def add(ticker: str, reply: httpx2.Response) -> tuple[int, str, str, str | None]:
        with respx.mock(assert_all_called=False) as mock:
            mock.get(COMPANY_TICKERS_URL).mock(return_value=reply)
            return error_of(api.post(f"{V1}/watchlist", json={"ticker": ticker}))

    tickers = httpx2.Response(200, content=fx.load("company_tickers.json"))
    assert add("NOPE", tickers) == (404, "ticker_not_found", "Unknown ticker.", None)
    assert add("not a ticker!", tickers) == (
        422,
        "invalid_ticker",
        "The ticker is invalid.",
        "ticker",
    )
    assert add("SYNW", httpx2.Response(200, json=["no mapping"])) == (
        502,
        "sec_bad_payload",
        SEC_ODD,
        None,
    )
    assert add("SYNW", httpx2.Response(503)) == SEC_DOWN
    assert add("SYNW", httpx2.Response(403)) == (502, "sec_http_error", SEC_ODD, None)
    assert add("SYNW", httpx2.Response(404)) == (502, "sec_not_found", SEC_ODD, None)
    assert error_of(api.post(f"{V1}/watchlist", json={"cik": "abc"})) == (
        422,
        "invalid_cik",
        "The CIK is invalid.",
        "cik",
    )
    monkeypatch.setattr(edgar_service, "MAX_WATCHLIST", 0)
    full = api.post(f"{V1}/watchlist", json={"cik": CIK})
    assert error_of(full) == (409, "watchlist_full", "The watchlist is full.", None)


def test_sync_errors(api: TestClient) -> None:
    path = f"{V1}/issuers/{CIK}/sync"
    assert error_of(api.post(path)) == NOT_WATCHED
    _watch(api)
    for reply, expected in (
        (httpx2.Response(404), (404, "issuer_not_found", "SEC has no such issuer.", None)),
        (httpx2.Response(503), SEC_DOWN),
        (httpx2.Response(403), (502, "sec_http_error", SEC_ODD, None)),
        (httpx2.Response(200, json=[]), (502, "sec_bad_payload", SEC_ODD, None)),
    ):
        with respx.mock() as mock:
            mock.get(submissions_url(CIK)).mock(return_value=reply)
            assert error_of(api.post(path)) == expected


def test_reading_an_issuer_that_was_not_synced(api: TestClient) -> None:
    assert error_of(api.get(f"{V1}/issuers/{CIK}/facts")) == NOT_SYNCED
    assert error_of(api.get(f"{V1}/issuers/{CIK}/filings")) == NOT_SYNCED


def test_index_errors(api: TestClient, session_factory: sessionmaker[Session]) -> None:
    path = f"{V1}/issuers/{CIK}/filings/index"
    assert error_of(api.post(path, json={})) == NOT_WATCHED
    _watch(api)
    assert error_of(api.post(path, json={})) == (
        404,
        "issuer_not_found",
        "Sync the issuer before indexing filings.",
        None,
    )
    url = _seed_filing(session_factory)
    assert error_of(api.post(path, json={"accessions": [fx.R_10K_2018]})) == (
        404,
        "filing_not_found",
        "The filing is not known for this issuer.",
        None,
    )
    for status, expected in ((503, SEC_DOWN), (403, (502, "sec_http_error", SEC_ODD, None))):
        with respx.mock() as mock:
            mock.get(url).respond(status)
            assert error_of(api.post(path, json={})) == expected


def test_index_with_a_public_store_inside_the_private_one(app: FastAPI, tmp_path: Path) -> None:
    app.state.settings = app.state.settings.model_copy(
        update={"public_blob_dir": tmp_path / "private" / "public"}
    )
    with client_for(app) as api:
        response = api.post(f"{V1}/issuers/{CIK}/filings/index", json={})
    assert error_of(response) == (
        503,
        "public_store_location_unsafe",
        "The public document store is misconfigured.",
        None,
    )


def test_sec_without_a_user_agent(postgres_url: str) -> None:
    with api_client(make_settings(database_url=postgres_url)) as api:
        assert error_of(api.post(f"{V1}/watchlist", json={"ticker": "SYNW"})) == NO_AGENT
        assert error_of(api.post(f"{V1}/issuers/{CIK}/sync")) == NO_AGENT
        assert error_of(api.post(f"{V1}/issuers/{CIK}/filings/index", json={})) == NO_AGENT


SYNC: dict[str, Any] = {"start": "2023-01-01", "end": "2024-12-31"}


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (
            bad_key_response(),
            (502, "fred_bad_api_key", "FRED rejected the configured API key.", None),
        ),
        (
            rate_limited_response("1"),
            (503, "fred_rate_limited", "FRED rate limit reached; try again later.", None),
        ),
        (httpx2.Response(503), (502, "fred_unavailable", "FRED is unavailable.", None)),
        (
            httpx2.Response(200, text="<html>"),
            (502, "fred_invalid_response", "FRED returned an unexpected response.", None),
        ),
        (
            httpx2.Response(400, json={"error_message": "Bad Request.  Synthetic."}),
            (502, "fred_bad_request", "FRED rejected the request parameters.", None),
        ),
        (
            httpx2.Response(
                400, json={"error_message": "Bad Request.  The series does not exist."}
            ),
            (404, "fred_series_not_found", "FRED has no series with that id.", None),
        ),
    ],
)
def test_fred_errors(
    api: TestClient, reply: httpx2.Response, expected: tuple[int, str, str, str | None]
) -> None:
    with respx.mock() as mock:
        mock.get(f"{FRED}/series").mock(return_value=reply)
        assert error_of(api.post(f"{V1}/macro/WITESTERR/sync", json=SYNC)) == expected


def test_fred_error_after_the_metadata_request(api: TestClient) -> None:
    with respx.mock() as mock:
        mock.get(f"{FRED}/series").respond(json=series_payload("WITESTERR"))
        mock.get(f"{FRED}/series/observations").respond(503)
        response = api.post(f"{V1}/macro/WITESTERR/sync", json=SYNC)
    assert error_of(response) == (502, "fred_unavailable", "FRED is unavailable.", None)


def test_fred_without_a_key(postgres_url: str) -> None:
    with api_client(make_settings(database_url=postgres_url)) as api:
        assert error_of(api.post(f"{V1}/macro/CPIAUCSL/sync", json=SYNC)) == (
            503,
            "fred_disabled",
            "FRED integration is disabled: no API key is configured.",
            None,
        )
