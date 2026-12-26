"""SEC sync, persistence and the research API against migrated PostgreSQL.

SEC is mocked with respx (synthetic SEC-shaped JSON, no network). The session is stubbed (auth
is covered by test_auth_flow.py and test_route_auth.py).
"""

from __future__ import annotations

import copy
import json
import uuid
from collections.abc import Iterator
from datetime import date
from decimal import Decimal
from typing import Any

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session, sessionmaker

from app.auth.deps import AuthContext, require_auth
from app.auth.service import utcnow
from app.core.config import Settings
from app.main import create_app
from app.research.edgar.cik import COMPANY_TICKERS_URL, companyfacts_url, submissions_url
from app.research.models import Fact, Filing, Issuer, SourceCache, Watchlist
from tests.support import sec_fixtures as fx

pytestmark = pytest.mark.integration

V1 = "/api/v1/research"
UA = "Synthetic Research Test test-owner@example.com"
CIKS = (fx.WIDGETS_CIK, fx.RETAIL_CIK)


def _settings(postgres_url: str, **kw: Any) -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        env="test",
        log_level="WARNING",
        database_url=SecretStr(postgres_url),
        sec_requests_per_second=10,
        sec_cache_ttl_seconds=0,  # always revalidate (exercise conditional requests)
        **kw,
    )


def _client(settings: Settings) -> TestClient:
    app = create_app(settings)
    now = utcnow()
    app.dependency_overrides[require_auth] = lambda: AuthContext(
        owner_id=uuid.uuid4(),
        username="synthetic-owner",
        workspace_id=uuid.uuid4(),
        session_id=uuid.uuid4(),
        idle_expires_at=now,
        absolute_expires_at=now,
    )
    return TestClient(app, raise_server_exceptions=False, headers={"Origin": "http://testserver"})


@pytest.fixture(autouse=True)
def _clean(session_factory: sessionmaker[Session]) -> Iterator[None]:
    def wipe() -> None:
        with session_factory() as s, s.begin():
            s.execute(delete(Fact).where(Fact.cik.in_(CIKS)))
            s.execute(delete(Filing).where(Filing.cik.in_(CIKS)))
            s.execute(delete(Issuer).where(Issuer.cik.in_(CIKS)))
            s.execute(delete(Watchlist))
            s.execute(delete(SourceCache))

    wipe()
    yield
    wipe()


@pytest.fixture
def api(postgres_url: str) -> Iterator[TestClient]:
    with _client(_settings(postgres_url, sec_user_agent=UA)) as client:
        yield client


def _json(doc: Any) -> bytes:
    return json.dumps(doc).encode()


def _conditional(body: bytes, etag: str) -> Any:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.headers.get("If-None-Match") == etag:
            return httpx.Response(304)
        return httpx.Response(200, content=body, headers={"ETag": etag})

    return respond


def _mock_issuer(mock: respx.MockRouter, cik: str, *, etag: str = '"v1"') -> None:
    for url, name in (
        (submissions_url(cik), f"submissions_CIK{cik}.json"),
        (companyfacts_url(cik), f"companyfacts_CIK{cik}.json"),
    ):
        mock.get(url).mock(side_effect=_conditional(fx.load(name), etag))


def _watch(api: TestClient, cik: str) -> None:
    assert api.post(f"{V1}/watchlist", json={"cik": cik}).status_code == 201


def test_watchlist_by_ticker_and_cik(api: TestClient) -> None:
    with respx.mock() as mock:
        mock.get(COMPANY_TICKERS_URL).respond(200, content=fx.load("company_tickers.json"))
        created = api.post(f"{V1}/watchlist", json={"ticker": "synw", "label": "core"})
    assert created.status_code == 201, created.text
    assert created.json()["cik"] == fx.WIDGETS_CIK and created.json()["ticker"] == "SYNW"

    again = api.post(f"{V1}/watchlist", json={"cik": "990001"})
    assert again.status_code == 200 and again.json()["label"] == "core"
    _watch(api, f"CIK{fx.RETAIL_CIK}")
    listed = api.get(f"{V1}/watchlist").json()
    assert [w["cik"] for w in listed] == [fx.WIDGETS_CIK, fx.RETAIL_CIK]
    assert listed[0]["name"] is None and listed[0]["last_synced_at"] is None

    with respx.mock() as mock:
        mock.get(COMPANY_TICKERS_URL).respond(200, content=fx.load("company_tickers.json"))
        missing = api.post(f"{V1}/watchlist", json={"ticker": "NOPE"})
    assert missing.status_code == 404 and missing.json()["code"] == "ticker_not_found"
    assert api.post(f"{V1}/watchlist", json={"cik": "abc"}).status_code == 422
    both = api.post(f"{V1}/watchlist", json={"cik": "1", "ticker": "X"})
    assert both.status_code == 422


def test_sync_requires_watchlist(api: TestClient) -> None:
    with respx.mock(assert_all_called=False) as mock:
        _mock_issuer(mock, fx.WIDGETS_CIK)
        response = api.post(f"{V1}/issuers/{fx.WIDGETS_CIK}/sync")
        assert not mock.calls
    assert response.status_code == 409 and response.json()["code"] == "not_on_watchlist"


def test_sync_refuses_without_user_agent(postgres_url: str) -> None:
    with _client(_settings(postgres_url)) as client, respx.mock(assert_all_called=False) as mock:
        assert client.post(f"{V1}/watchlist", json={"cik": fx.WIDGETS_CIK}).status_code == 201
        response = client.post(f"{V1}/issuers/{fx.WIDGETS_CIK}/sync")
        assert not mock.calls
    assert response.status_code == 503 and response.json()["code"] == "sec_user_agent_missing"


def test_sync_persists_with_provenance_and_is_idempotent(
    api: TestClient, session_factory: sessionmaker[Session]
) -> None:
    _watch(api, fx.WIDGETS_CIK)
    with respx.mock() as mock:
        _mock_issuer(mock, fx.WIDGETS_CIK)
        first = api.post(f"{V1}/issuers/990001/sync")
        assert first.status_code == 200, first.text
        report = first.json()
        assert report["mode"] == "synchronous"
        assert report["filings_seen"] == 4 and report["filings_inserted"] == 4
        assert report["facts_inserted"] == report["facts_seen"] == 15
        assert report["facts_duplicate"] == 1 and report["facts_other_forms"] == 1
        assert [s["origin"] for s in report["sources"]] == ["network", "network"]
        assert report["older_filing_pages_skipped"] == 1

        # Second sync: conditional requests get 304, nothing new is written.
        second = api.post(f"{V1}/issuers/{fx.WIDGETS_CIK}/sync").json()
        assert [s["origin"] for s in second["sources"]] == ["not_modified", "not_modified"]
        assert second["facts_inserted"] == 0 and second["filings_inserted"] == 0
        assert second["sources"][1]["content_sha256"] == report["sources"][1]["content_sha256"]
        conditional = [c.request for c in mock.calls][-2:]
        assert all(r.headers["If-None-Match"] == '"v1"' for r in conditional)
        assert all(r.headers["User-Agent"] == UA for r in conditional)

    with session_factory() as s:
        issuer = s.get(Issuer, fx.WIDGETS_CIK)
        assert issuer is not None and issuer.name == "Synthetic Widgets Corp"
        sources = issuer.metadata_["sources"]
        assert sources["companyfacts"]["url"] == companyfacts_url(fx.WIDGETS_CIK)
        assert len(sources["companyfacts"]["content_sha256"]) == 64
        forms = s.scalars(select(Filing.form).where(Filing.cik == fx.WIDGETS_CIK)).all()
        assert sorted(forms) == ["10-K", "10-K", "10-K/A", "10-Q"]
        amendment = s.get(Filing, fx.W_10KA_2023)
        assert amendment is not None and amendment.source_url.endswith("/syn-10ka2023.htm")
        cached = s.scalars(select(SourceCache.url)).all()
        assert set(cached) == {submissions_url(fx.WIDGETS_CIK), companyfacts_url(fx.WIDGETS_CIK)}

    listed = api.get(f"{V1}/watchlist").json()
    assert listed[0]["name"] == "Synthetic Widgets Corp" and listed[0]["last_synced_at"]


def test_filing_first_seen_in_facts_gets_primary_document_url_later(
    api: TestClient, session_factory: sessionmaker[Session]
) -> None:
    _watch(api, fx.WIDGETS_CIK)
    full = fx.widgets_submissions()
    partial = copy.deepcopy(full)
    recent = partial["filings"]["recent"]
    keep = [i for i, a in enumerate(recent["accessionNumber"]) if a != fx.W_10KA_2023]
    partial["filings"]["recent"] = {k: [v[i] for i in keep] for k, v in recent.items()}

    with respx.mock() as mock:
        subs = mock.get(submissions_url(fx.WIDGETS_CIK))
        subs.side_effect = [
            httpx.Response(200, content=_json(partial), headers={"ETag": '"a"'}),
            httpx.Response(200, content=_json(full), headers={"ETag": '"b"'}),
        ]
        mock.get(companyfacts_url(fx.WIDGETS_CIK)).respond(
            200, content=fx.load(f"companyfacts_CIK{fx.WIDGETS_CIK}.json")
        )
        assert api.post(f"{V1}/issuers/{fx.WIDGETS_CIK}/sync").status_code == 200
        with session_factory() as s:
            row = s.get(Filing, fx.W_10KA_2023)
            assert row is not None and row.primary_document is None
            assert row.source_url.endswith(f"/{fx.W_10KA_2023}-index.htm")
        assert api.post(f"{V1}/issuers/{fx.WIDGETS_CIK}/sync").status_code == 200

    with session_factory() as s:
        row = s.get(Filing, fx.W_10KA_2023)
        assert row is not None and row.primary_document == "syn-10ka2023.htm"
        assert row.source_url.endswith("/syn-10ka2023.htm")
        # Filings that already had their primary document keep their URL unchanged.
        original = s.get(Filing, fx.W_10K_2023)
        assert original is not None and not original.source_url.endswith("-index.htm")


def test_bad_company_tickers_payload_is_a_bad_gateway(api: TestClient) -> None:
    with respx.mock() as mock:
        mock.get(COMPANY_TICKERS_URL).respond(200, content=b'["not", "a", "mapping"]')
        response = api.post(f"{V1}/watchlist", json={"ticker": "SYNW"})
    assert response.status_code == 502 and response.json()["code"] == "sec_bad_payload"
    invalid = api.post(f"{V1}/watchlist", json={"ticker": "not a ticker!"})
    assert invalid.status_code == 422 and invalid.json()["code"] == "invalid_ticker"


def test_amendments_never_overwrite_original_facts(
    api: TestClient, session_factory: sessionmaker[Session]
) -> None:
    _watch(api, fx.WIDGETS_CIK)
    full = fx.widgets_companyfacts()
    before = copy.deepcopy(full)
    for concept in before["facts"]["us-gaap"].values():
        for unit, entries in concept["units"].items():
            concept["units"][unit] = [e for e in entries if e["accn"] != fx.W_10KA_2023]

    with respx.mock() as mock:
        mock.get(submissions_url(fx.WIDGETS_CIK)).respond(
            200, content=fx.load(f"submissions_CIK{fx.WIDGETS_CIK}.json")
        )
        facts_route = mock.get(companyfacts_url(fx.WIDGETS_CIK))
        facts_route.side_effect = [
            httpx.Response(200, content=_json(before), headers={"ETag": '"a"'}),
            httpx.Response(200, content=_json(full), headers={"ETag": '"b"'}),
        ]
        assert api.post(f"{V1}/issuers/{fx.WIDGETS_CIK}/sync").status_code == 200
        later = api.post(f"{V1}/issuers/{fx.WIDGETS_CIK}/sync").json()
    assert later["facts_inserted"] == 2  # the 10-K/A revenue and net income only

    with session_factory() as s:
        rows = s.execute(
            select(Fact.accession, Fact.value)
            .where(Fact.cik == fx.WIDGETS_CIK, Fact.tag == "Revenues")
            .where(Fact.end_date == date(2023, 12, 31), Fact.fiscal_period == "FY")
            .where(Fact.start_date == date(2023, 1, 1))
            .order_by(Fact.filed_date)
        ).all()
        assert [(a, v) for a, v in rows] == [
            (fx.W_10K_2023, Decimal("1200000000")),
            (fx.W_10KA_2023, Decimal("1150000000")),
        ]
        total = s.scalar(select(func.count()).select_from(Fact).where(Fact.cik == fx.WIDGETS_CIK))
        assert total == 15


def test_annual_facts_endpoint_with_restatement_and_cutoff(api: TestClient) -> None:
    _watch(api, fx.WIDGETS_CIK)
    with respx.mock() as mock:
        _mock_issuer(mock, fx.WIDGETS_CIK)
        assert api.post(f"{V1}/issuers/{fx.WIDGETS_CIK}/sync").status_code == 200

    body = api.get(f"{V1}/issuers/990001/facts", params={"metric": "revenue"}).json()
    assert body["cik"] == fx.WIDGETS_CIK and body["as_of"] is None
    assert body["source"]["url"] == companyfacts_url(fx.WIDGETS_CIK)
    [revenue] = body["metrics"]
    assert revenue["metric"] == "revenue" and revenue["unit"] == "USD"
    fy23 = revenue["values"][-1]
    assert fy23["period_end"] == "2023-12-31"
    assert fy23["value"] == "1150000000"  # decimals serialize as strings
    assert fy23["original"]["value"] == "1200000000" and fy23["original"]["form"] == "10-K"
    assert fy23["latest"]["form"] == "10-K/A" and fy23["restated"] is True
    assert fy23["latest"]["filing_url"].startswith("https://www.sec.gov/Archives/edgar/data/")
    assert fy23["latest"]["fact_id"]

    cutoff = api.get(
        f"{V1}/issuers/{fx.WIDGETS_CIK}/facts", params={"metric": "revenue", "as_of": "2024-03-01"}
    ).json()
    fy23_cut = cutoff["metrics"][0]["values"][-1]
    assert fy23_cut["value"] == "1200000000" and fy23_cut["restated"] is False

    everything = api.get(f"{V1}/issuers/{fx.WIDGETS_CIK}/facts").json()
    by_metric = {m["metric"]: m for m in everything["metrics"]}
    assert list(by_metric) == ["revenue", "net_income", "operating_cash_flow", "capex"]
    assert by_metric["capex"]["status"] == "unavailable"
    assert all(v["value"] is None for v in by_metric["capex"]["values"])
    assert by_metric["net_income"]["values"][0]["status"] == "unavailable"  # FY2021 missing


def test_issuer_not_found_and_missing_companyfacts(api: TestClient) -> None:
    _watch(api, fx.WIDGETS_CIK)
    _watch(api, fx.RETAIL_CIK)
    with respx.mock() as mock:
        mock.get(submissions_url(fx.WIDGETS_CIK)).respond(404)
        mock.get(submissions_url(fx.RETAIL_CIK)).respond(
            200, content=fx.load(f"submissions_CIK{fx.RETAIL_CIK}.json")
        )
        mock.get(companyfacts_url(fx.RETAIL_CIK)).respond(404)
        missing = api.post(f"{V1}/issuers/{fx.WIDGETS_CIK}/sync")
        no_facts = api.post(f"{V1}/issuers/{fx.RETAIL_CIK}/sync")
    assert missing.status_code == 404 and missing.json()["code"] == "issuer_not_found"
    assert no_facts.status_code == 200
    assert no_facts.json()["companyfacts_available"] is False
    facts = api.get(f"{V1}/issuers/{fx.RETAIL_CIK}/facts").json()
    assert {m["status"] for m in facts["metrics"]} == {"unavailable"}

    assert api.get(f"{V1}/issuers/{fx.WIDGETS_CIK}/facts").status_code == 404
    assert api.get(f"{V1}/issuers/not-a-cik/facts").json()["code"] == "invalid_cik"
    assert api.get(f"{V1}/issuers/1/facts", params={"metric": "ebitda"}).status_code == 422


def test_sec_outage_is_reported_as_unavailable(api: TestClient) -> None:
    _watch(api, fx.WIDGETS_CIK)
    with respx.mock() as mock:
        mock.get(submissions_url(fx.WIDGETS_CIK)).respond(400)
        response = api.post(f"{V1}/issuers/{fx.WIDGETS_CIK}/sync")
    assert response.status_code == 502 and response.json()["code"] == "sec_http_error"
