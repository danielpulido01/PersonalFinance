"""FRED sync + latest/point-in-time reads against migrated PostgreSQL (respx, synthetic data)."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.api.research_macro import get_fred_client
from app.auth.deps import AuthContext, require_auth
from app.auth.service import utcnow
from app.core.config import Settings
from app.main import create_app
from app.research.fred.client import FredClient
from app.research.fred.service import query_observations, revision_counts, store_observations
from app.research.models import MacroObservation
from tests.support.fred_fixtures import (
    FAKE_KEY,
    FRED,
    bad_key_response,
    observations_payload,
    rate_limited_response,
    series_payload,
    vintage_observations_payload,
)

pytestmark = pytest.mark.integration

SYNC_BODY = {"start": "2023-01-01", "end": "2024-12-31"}


@pytest.fixture
def app(postgres_url: str) -> FastAPI:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        env="test",
        log_level="WARNING",
        database_url=SecretStr(postgres_url),
        fred_api_key=SecretStr(FAKE_KEY),
    )
    application = create_app(settings)
    now = utcnow()
    # Auth is covered by test_auth_flow.py; the session is stubbed here.
    application.dependency_overrides[require_auth] = lambda: AuthContext(
        owner_id=uuid.uuid4(),
        username="synthetic-owner",
        workspace_id=uuid.uuid4(),
        session_id=uuid.uuid4(),
        idle_expires_at=now,
        absolute_expires_at=now,
    )

    def client_override() -> Iterator[FredClient]:
        with FredClient(settings.fred_api_key, page_limit=2, sleep=lambda _s: None) as c:
            yield c

    application.dependency_overrides[get_fred_client] = client_override
    return application


@pytest.fixture
def api(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(
        app, raise_server_exceptions=False, headers={"Origin": "http://testserver"}
    ) as client:
        yield client


def _mock_fred(
    router: respx.MockRouter,
    series_id: str,
    pages: list[dict[str, Any]] | dict[str, Any],
    **series_kw: Any,
) -> respx.Route:
    router.get(f"{FRED}/series").respond(json=series_payload(series_id, **series_kw))
    pages = pages if isinstance(pages, list) else [pages]
    return router.get(f"{FRED}/series/observations").mock(
        side_effect=[httpx.Response(200, json=p) for p in pages]
    )


def _paged(rows: list[tuple[str, str]], realtime: tuple[str, str]) -> list[dict[str, Any]]:
    return [
        observations_payload(rows[i : i + 2], realtime=realtime, count=len(rows), offset=i, limit=2)
        for i in range(0, len(rows), 2)
    ]


def _values(body: dict[str, Any]) -> dict[str, str | None]:
    return {o["date"]: o["value"] for o in body["observations"]}


CPI_V1 = [
    ("2023-01-01", "300.0"),
    ("2023-02-01", "301.0"),
    ("2023-03-01", "."),
    ("2024-01-01", "309.0"),
    ("2024-02-01", "310.5"),
    ("2024-03-01", "311.0"),
]


def test_sync_metadata_observations_nulls_and_pagination(api: TestClient) -> None:
    with respx.mock(assert_all_called=True) as router:
        obs_route = _mock_fred(
            router,
            "CPIAUCSL",
            _paged(CPI_V1, ("2026-12-20", "2026-12-20")),
            units="Synthetic Index 1982-1984=100",
        )
        response = api.post("/api/v1/research/macro/cpiaucsl/sync", json=SYNC_BODY)
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["fetched"], body["inserted"], body["revised"], body["missing"]) == (6, 6, 0, 1)
    assert body["vintage"] is False
    assert body["series"]["units"] == "Synthetic Index 1982-1984=100"  # from the response
    assert body["series"]["frequency"] == "Monthly"
    assert body["series"]["source_uri"] == "https://fred.stlouisfed.org/series/CPIAUCSL"
    assert obs_route.call_count == 3
    sent = obs_route.calls[0].request.url.params
    assert (sent["observation_start"], sent["observation_end"]) == ("2023-01-01", "2024-12-31")

    got = api.get("/api/v1/research/macro/CPIAUCSL", params={"include_yoy": "true"})
    assert got.status_code == 200
    data = got.json()
    assert data["view"] == "latest" and data["as_of"] is None
    values = _values(data)
    assert values["2023-03-01"] is None  # "." stored as NULL, never zero
    assert values["2024-02-01"] == "310.5"
    assert data["missing_count"] == 1
    yoy = {o["date"]: o["yoy_pct_change"] for o in data["observations"]}
    assert Decimal(yoy["2024-01-01"]) == 3
    assert Decimal(yoy["2024-02-01"]).quantize(Decimal("0.0001")) == Decimal("3.1561")
    assert yoy["2024-03-01"] is None  # base missing: no forward fill
    assert yoy["2023-01-01"] is None
    first = data["observations"][0]
    assert first["realtime_start"] == first["realtime_end"] == "2026-12-20"
    assert first["revision"] == 1 and first["retrieved_at"]

    window = api.get(
        "/api/v1/research/macro/CPIAUCSL", params={"start": "2024-01-01", "end": "2024-02-01"}
    )
    assert list(_values(window.json())) == ["2024-01-01", "2024-02-01"]


def test_revisions_latest_vs_point_in_time(
    api: TestClient, session_factory: sessionmaker[Session]
) -> None:
    rows_day1 = [("2024-01-01", "5.33"), ("2024-02-01", "5.33"), ("2024-03-01", ".")]
    with respx.mock(assert_all_called=True) as router:
        _mock_fred(router, "FEDFUNDS", _paged(rows_day1, ("2026-12-01", "2026-12-01")))
        assert (
            api.post("/api/v1/research/macro/FEDFUNDS/sync", json=SYNC_BODY).json()["inserted"] == 3
        )

    # Same data again (same real-time day): nothing new is stored.
    with respx.mock(assert_all_called=True) as router:
        _mock_fred(router, "FEDFUNDS", _paged(rows_day1, ("2026-12-01", "2026-12-01")))
        again = api.post("/api/v1/research/macro/FEDFUNDS/sync", json=SYNC_BODY).json()
    assert (again["inserted"], again["revised"], again["unchanged"]) == (0, 0, 3)

    # A later fetch: Feb revised, the missing March value now published, Jan unchanged.
    rows_day2 = [("2024-01-01", "5.33"), ("2024-02-01", "5.31"), ("2024-03-01", "5.30")]
    with respx.mock(assert_all_called=True) as router:
        _mock_fred(router, "FEDFUNDS", _paged(rows_day2, ("2026-12-15", "2026-12-15")))
        later = api.post("/api/v1/research/macro/FEDFUNDS/sync", json=SYNC_BODY).json()
    assert (later["inserted"], later["revised"], later["unchanged"]) == (0, 2, 1)

    with session_factory() as session, session.begin():
        assert revision_counts(session, "FEDFUNDS") == {
            date(2024, 1, 1): 1,
            date(2024, 2, 1): 2,
            date(2024, 3, 1): 2,
        }
        total = session.scalar(select(func.count()).where(MacroObservation.series_id == "FEDFUNDS"))
        assert total == 5  # rows are only ever added

    latest = api.get("/api/v1/research/macro/FEDFUNDS").json()
    assert latest["view"] == "latest"
    assert _values(latest) == {"2024-01-01": "5.33", "2024-02-01": "5.31", "2024-03-01": "5.30"}
    assert {o["date"]: o["revision"] for o in latest["observations"]}["2024-02-01"] == 2

    pit = api.get("/api/v1/research/macro/FEDFUNDS", params={"as_of": "2026-12-10"}).json()
    assert pit["view"] == "point_in_time" and pit["as_of"] == "2026-12-10"
    assert _values(pit) == {"2024-01-01": "5.33", "2024-02-01": "5.33", "2024-03-01": None}
    assert pit["missing_count"] == 1

    before_any = api.get("/api/v1/research/macro/FEDFUNDS", params={"as_of": "2026-11-30"})
    assert before_any.json()["observations"] == []  # nothing was known (to us) yet


def test_vintage_sync_point_in_time(api: TestClient) -> None:
    vintages = [
        ("2024-02-13", "2024-03-11", "2024-01-01", "4.10"),
        ("2024-03-12", "9999-12-31", "2024-01-01", "4.15"),
        ("2024-03-12", "9999-12-31", "2024-02-01", "4.20"),
    ]
    body = {**SYNC_BODY, "realtime_start": "1776-07-04", "realtime_end": "9999-12-31"}
    with respx.mock(assert_all_called=True) as router:
        route = _mock_fred(
            router, "DGS10", vintage_observations_payload(vintages), frequency="Daily"
        )
        synced = api.post("/api/v1/research/macro/DGS10/sync", json=body).json()
    assert synced["vintage"] is True
    assert (synced["inserted"], synced["revised"]) == (2, 1)
    sent = route.calls.last.request.url.params
    assert (sent["realtime_start"], sent["realtime_end"]) == ("1776-07-04", "9999-12-31")

    # Re-sync of the same vintages: unchanged.
    with respx.mock(assert_all_called=True) as router:
        _mock_fred(router, "DGS10", vintage_observations_payload(vintages), frequency="Daily")
        again = api.post("/api/v1/research/macro/DGS10/sync", json=body).json()
    assert again["unchanged"] == 3

    first_release = api.get("/api/v1/research/macro/DGS10", params={"as_of": "2024-03-01"})
    assert _values(first_release.json()) == {"2024-01-01": "4.10"}  # Feb not yet released
    revised = api.get("/api/v1/research/macro/DGS10", params={"as_of": "2024-03-12"})
    assert _values(revised.json()) == {"2024-01-01": "4.15", "2024-02-01": "4.20"}
    assert _values(api.get("/api/v1/research/macro/DGS10").json())["2024-01-01"] == "4.15"


def test_bad_key_is_rejected_and_redacted(
    api: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    with respx.mock(assert_all_called=True) as router, caplog.at_level(logging.DEBUG):
        router.get(f"{FRED}/series").mock(return_value=bad_key_response())
        response = api.post("/api/v1/research/macro/WITESTBADKEY/sync", json=SYNC_BODY)
    assert response.status_code == 502
    assert response.json()["code"] == "fred_bad_api_key"
    assert FAKE_KEY not in response.text
    for record in caplog.records:
        assert FAKE_KEY not in f"{record.getMessage()} {record.__dict__}"
    assert api.get("/api/v1/research/macro/WITESTBADKEY").status_code == 404  # nothing stored


def test_rate_limited(api: TestClient) -> None:
    with respx.mock(assert_all_called=True) as router:
        router.get(f"{FRED}/series").mock(return_value=rate_limited_response("5"))
        response = api.post("/api/v1/research/macro/WITEST429/sync", json=SYNC_BODY)
    assert response.status_code == 503
    assert response.json()["code"] == "fred_rate_limited"


def test_validation(api: TestClient) -> None:
    bad = [
        {"start": "2024-02-01", "end": "2024-01-01"},
        {**SYNC_BODY, "realtime_start": "2024-01-01"},
        {**SYNC_BODY, "unexpected": 1},
    ]
    with respx.mock(assert_all_called=True):  # nothing may reach FRED
        for body in bad:
            assert api.post("/api/v1/research/macro/CPIAUCSL/sync", json=body).status_code == 422
        assert api.post("/api/v1/research/macro/bad%20id/sync", json=SYNC_BODY).status_code == 422
    assert api.get("/api/v1/research/macro/NOSUCHSERIES").status_code == 404


def test_service_tie_break_same_day_revision(session_factory: sessionmaker[Session]) -> None:
    """Two different values for one real-time period: the higher revision wins."""
    from app.research.fred.client import Observation, SeriesMetadata

    meta = SeriesMetadata(
        series_id="WITESTSAMEDAY",
        title="Synthetic",
        units="Synthetic Units",
        units_short=None,
        frequency="Monthly",
        frequency_short=None,
        seasonal_adjustment=None,
        notes=None,
        last_updated=None,
        observation_start=None,
        observation_end=None,
        realtime_start=None,
        realtime_end=None,
    )
    day = date(2026, 12, 20)
    at = datetime(2026, 12, 20, tzinfo=UTC)
    for value in ("1.0", "1.1"):
        obs = [Observation(date(2024, 1, 1), day, day, Decimal(value))]
        with session_factory() as session, session.begin():
            store_observations(session, meta, obs, vintage=False, retrieved_at=at)
    with session_factory() as session, session.begin():
        rows = query_observations(session, "WITESTSAMEDAY")
        assert [(r.value, r.revision) for r in rows] == [(Decimal("1.1"), 2)]
        pit = query_observations(session, "WITESTSAMEDAY", as_of=day)
        assert [r.revision for r in pit] == [2]
