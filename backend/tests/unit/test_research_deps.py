"""Every research route gets its SEC client from one overridable dependency (issue #46).

No database and no network: the SEC client has a mock transport and an in-memory cache.
"""

from __future__ import annotations

import httpx2
from fastapi import FastAPI

from app.api.research_deps import get_edgar_client_factory
from app.core.http import RateLimiter
from app.main import create_app
from app.research.edgar.cache import MemoryResponseCache
from app.research.edgar.client import EdgarClient
from tests.support.api import client_for, login_as, make_settings

V1 = "/api/v1/research"
UA = "Synthetic Research Test test-owner@example.com"


def _app(requests: list[httpx2.Request]) -> FastAPI:
    app = create_app(make_settings())  # no User-Agent: the real factory answers 503
    login_as(app)

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(200, json={})  # a ticker list without any ticker

    def build() -> EdgarClient:
        return EdgarClient(
            user_agent=UA,
            cache=MemoryResponseCache(),
            limiter=RateLimiter(1000),
            transport=httpx2.MockTransport(handler),
        )

    app.dependency_overrides[get_edgar_client_factory] = lambda: build
    return app


def test_adding_by_ticker_uses_the_overridden_sec_client() -> None:
    requests: list[httpx2.Request] = []
    with client_for(_app(requests)) as client:
        response = client.post(f"{V1}/watchlist", json={"ticker": "SYNW"})
    assert len(requests) == 1
    assert response.status_code == 404 and response.json()["code"] == "ticker_not_found"


def test_adding_by_ticker_without_a_user_agent_is_refused() -> None:
    app = create_app(make_settings())
    login_as(app)
    with client_for(app) as client:
        response = client.post(f"{V1}/watchlist", json={"ticker": "SYNW"})
        # A CIK needs no SEC request, so it gets past the client (here to an invalid CIK).
        by_cik = client.post(f"{V1}/watchlist", json={"cik": "abc"})
    assert (response.status_code, response.json()["code"]) == (503, "sec_user_agent_missing")
    assert (by_cik.status_code, by_cik.json()["code"]) == (422, "invalid_cik")
