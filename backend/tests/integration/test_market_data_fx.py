"""FX import/revisions and the /market-data API against a migrated PostgreSQL.

Market data is global (not workspace-scoped), so every test uses its own SYNTHETIC source name
and far-future dates (2090s), and deletes its rows afterwards.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session, sessionmaker

from app.auth.deps import AuthContext, require_auth
from app.auth.service import utcnow
from app.core.config import Settings
from app.main import create_app
from app.market_data.fx import USD_CRC, FxObservation, RateBasis, ResolvedRate, lookup_rate
from app.market_data.fx_csv import FxCsvLayout, parse_fx_csv
from app.market_data.fx_store import DbFxProvider, RowOutcome, import_fx_rows
from app.market_data.models import FxRate, PriceKind
from app.market_data.providers import DateRange, FxProvider

pytestmark = pytest.mark.integration

URL = "/api/v1/market-data"
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "market_data"
HEADER = "date,base_currency,quote_currency,kind,rate,source\n"


@pytest.fixture
def source(session_factory: sessionmaker[Session]) -> Iterator[str]:
    name = f"SYNTHETIC-{uuid.uuid4().hex[:12]}"
    yield name
    with session_factory() as s, s.begin():
        s.execute(delete(FxRate).where(FxRate.source == name))


@pytest.fixture
def api(postgres_url: str) -> Iterator[TestClient]:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        env="test",
        log_level="WARNING",
        database_url=SecretStr(postgres_url),
    )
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
    with TestClient(
        app, raise_server_exceptions=False, headers={"Origin": "http://testserver"}
    ) as client:
        yield client


def _upload(api: TestClient, content: bytes, **form: str) -> dict[str, Any]:
    response = api.post(
        f"{URL}/import",
        data={"kind": "fx", **form},
        files={"file": ("synthetic-fx.csv", content, "text/csv")},
    )
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def _count(session_factory: sessionmaker[Session], source: str) -> int:
    with session_factory() as s:
        return (
            s.scalar(select(func.count()).select_from(FxRate).where(FxRate.source == source)) or 0
        )


def test_bccr_import_is_idempotent(
    api: TestClient, session_factory: sessionmaker[Session], source: str
) -> None:
    content = (FIXTURES / "synthetic_bccr_usd_crc.csv").read_bytes()
    first = _upload(api, content, layout="bccr", source=source)
    assert first["status"] == "imported"
    assert (first["inserted"], first["revised"], first["unchanged"]) == (10, 0, 0)
    second = _upload(api, content, layout="bccr", source=source)
    assert (second["inserted"], second["revised"], second["unchanged"]) == (0, 0, 10)
    assert _count(session_factory, source) == 10
    with session_factory() as s:
        row = s.scalars(
            select(FxRate).where(
                FxRate.source == source,
                FxRate.rate_date == date(2026, 1, 2),
                FxRate.price_kind == PriceKind.SELL,
            )
        ).one()
    assert (row.base_currency, row.quote_currency, row.rate, row.revision) == (
        "USD",
        "CRC",
        Decimal("510.000000000000"),
        1,
    )


def test_changed_value_creates_a_new_revision(
    api: TestClient, session_factory: sessionmaker[Session], source: str
) -> None:
    v1 = f"{HEADER}2090-03-02,USD,CRC,reference,500.00,{source}\n"
    v1 += f"2090-03-03,USD,CRC,reference,501.00,{source}\n"
    assert _upload(api, v1.encode())["inserted"] == 2
    v2 = v1.replace("501.00", "502.50")
    changed = _upload(api, v2.encode())
    assert (changed["inserted"], changed["revised"], changed["unchanged"]) == (0, 1, 1)
    again = _upload(api, v2.encode())
    assert (again["inserted"], again["revised"], again["unchanged"]) == (0, 0, 2)
    # Reverting to the first value is a change relative to the latest revision.
    assert _upload(api, v1.encode())["revised"] == 1
    assert _count(session_factory, source) == 4

    params = {"source": source, "pair": "USD/CRC", "start": "2090-03-03", "end": "2090-03-03"}
    latest = api.get(f"{URL}/fx", params=params).json()
    mine = [o for o in latest["observations"] if o["source"] == source]
    assert [(o["revision"], o["rate"]) for o in mine] == [(3, "501.000000000000")]
    every = api.get(f"{URL}/fx", params={**params, "include_revisions": "true"}).json()
    revisions = [o for o in every["observations"] if o["source"] == source]
    assert [(o["revision"], o["rate"]) for o in revisions] == [
        (1, "501.000000000000"),
        (2, "502.500000000000"),
        (3, "501.000000000000"),
    ]


def test_rejected_file_stores_nothing(
    api: TestClient, session_factory: sessionmaker[Session], source: str
) -> None:
    content = f"{HEADER}2090-04-01,USD,CRC,mid,500,{source}\n2090-04-02,USD,CRC,mid,abc,{source}\n"
    result = _upload(api, content.encode())
    assert result["status"] == "rejected"
    assert [(e["row"], e["code"]) for e in result["errors"]] == [(3, "invalid_decimal")]
    assert _count(session_factory, source) == 0


def test_fx_endpoint_separates_actual_and_reference_and_flags_stale(
    api: TestClient, source: str
) -> None:
    content = (
        f"{HEADER}"
        f"2093-05-01,USD,CRC,buy,500.00,{source}\n"
        f"2093-05-01,USD,CRC,sell,510.00,{source}\n"
        f"2093-05-08,USD,CRC,actual,503.25,{source}\n"
    )
    assert _upload(api, content.encode())["inserted"] == 3
    fresh = api.get(
        f"{URL}/fx",
        params={"source": source, "pair": "USD/CRC", "start": "2093-05-01", "end": "2093-05-06"},
    )
    assert fresh.status_code == 200, fresh.text
    body = fresh.json()
    assert {o["kind"] for o in body["observations"] if o["source"] == source} == {"buy", "sell"}
    ref = body["reference_as_of_end"]
    assert ref["status"] == "fresh" and ref["basis"] == "reference"
    assert ref["rate"] == "505.000000000000" and ref["derivation"] == "midpoint"
    assert ref["rate_date"] == "2093-05-01" and ref["age_days"] == 5 and ref["source"] == source
    assert len(ref["observation_ids"]) == 2
    assert body["actual_as_of_end"]["status"] == "missing"

    later = api.get(
        f"{URL}/fx",
        params={"source": source, "pair": "USD/CRC", "start": "2093-05-01", "end": "2093-05-08"},
    ).json()
    assert later["reference_as_of_end"]["status"] == "stale"
    assert later["reference_as_of_end"]["age_days"] == 7
    actual = later["actual_as_of_end"]
    assert (actual["status"], actual["basis"], actual["rate"]) == (
        "fresh",
        "actual",
        "503.250000000000",
    )
    lenient = api.get(
        f"{URL}/fx",
        params={
            "source": source,
            "pair": "USD/CRC",
            "start": "2093-05-08",
            "end": "2093-05-08",
            "stale_after_days": 10,
        },
    ).json()
    assert lenient["reference_as_of_end"]["status"] == "fresh"

    inverse = api.get(
        f"{URL}/fx",
        params={"source": source, "pair": "CRC/USD", "start": "2093-05-01", "end": "2093-05-06"},
    ).json()
    inv = inverse["reference_as_of_end"]
    assert inv["inverted"] is True and inv["source_pair"] == "USD/CRC"
    assert inv["rate"] == "0.001980198020" and inv["source_rate"] == "505.000000000000"


def test_fx_endpoint_reports_missing_before_any_observation(api: TestClient, source: str) -> None:
    content = f"{HEADER}2094-01-05,USD,CRC,reference,500,{source}\n"
    _upload(api, content.encode())
    body = api.get(
        f"{URL}/fx",
        params={"source": source, "pair": "USD/CRC", "start": "1950-01-01", "end": "1950-01-31"},
    ).json()
    ref = body["reference_as_of_end"]
    assert ref["status"] == "missing" and ref["rate"] is None
    assert ref["missing_reason"] == "only_future_observations"


def test_store_and_provider(session_factory: sessionmaker[Session], source: str) -> None:
    content = (
        f"{HEADER}2095-02-01,USD,CRC,reference,500,{source}\n"
        f"2095-02-02,CRC,USD,reference,0.002,{source}\n"
    )
    parsed = parse_fx_csv(content.encode(), layout=FxCsvLayout.LONG)
    assert parsed.errors == []
    with session_factory() as s, s.begin():
        summary = import_fx_rows(s, parsed.rows)
    assert [o[1] for o in summary.outcomes] == [RowOutcome.INSERTED, RowOutcome.INSERTED]
    with session_factory() as s:
        provider = DbFxProvider(s)
        assert isinstance(provider, FxProvider)
        observations = provider.get_fx(USD_CRC, DateRange(date(2095, 2, 1), date(2095, 2, 28)))
    mine: list[FxObservation] = [o for o in observations if o.source == source]
    assert {str(o.pair) for o in mine} == {"USD/CRC", "CRC/USD"}
    assert all(o.id is not None for o in mine)
    rate = lookup_rate(mine, USD_CRC, date(2095, 2, 3), basis=RateBasis.REFERENCE)
    assert isinstance(rate, ResolvedRate)
    # The latest date is stored as CRC/USD: the USD/CRC rate is its derived inverse.
    assert rate.rate_date == date(2095, 2, 2) and rate.inverted
    assert rate.rate == Decimal("500.000000000000")
