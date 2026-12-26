"""Helpers for tests that load the committed SYNTHETIC demo dataset through the real API."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import delete, select
from sqlalchemy.orm import Session, sessionmaker

from app.auth.models import AuthSession, OwnerAccount
from app.core.config import Settings
from app.main import create_app
from app.research.models import (
    Chunk,
    Fact,
    Filing,
    FilingRevision,
    Issuer,
    MacroObservation,
    MacroSeries,
    ResearchRun,
    SourceCache,
    Watchlist,
)
from tests.support.imports import BLOB_KEY

REPO = Path(__file__).resolve().parents[3]
DEMO_DATA = REPO / "demo" / "data"
DEMO_PUBLIC = REPO / "demo" / "public"
DEMO_CIKS = ("0000990001", "0000990002")
DEMO_SERIES = ("SYNCPI", "SYNGAP")
ORIGIN = "http://testserver"
PASSWORD = "synthetic-demo-passphrase"
#: Synthetic FRED key (format-valid, not a real key); only ever sent to the replay transport.
FAKE_FRED_KEY = "synthetic0demo0fred0key000000000"


def demo_settings(postgres_url: str, tmp_path: Path, **kw: Any) -> Settings:
    values: dict[str, Any] = dict(
        env="test",
        log_level="WARNING",
        database_url=SecretStr(postgres_url),
        blob_dir=tmp_path / "private-blobs",
        public_blob_dir=tmp_path / "public",
        blob_key=SecretStr(BLOB_KEY),
        worker_lease_seconds=60,
        public_replay_dir=DEMO_PUBLIC,
        sec_user_agent="Synthetic Demo Evaluation demo-owner@example.com",
        sec_requests_per_second=10,
        sec_cache_ttl_seconds=0,
        fred_api_key=SecretStr(FAKE_FRED_KEY),
    )
    values.update(kw)
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


@contextmanager
def demo_client(settings: Settings) -> Iterator[TestClient]:
    app = create_app(settings)
    with TestClient(app, raise_server_exceptions=False, headers={"Origin": ORIGIN}) as client:
        yield client


def wipe_owner(factory: sessionmaker[Session]) -> None:
    """The owner is a singleton (see test_auth_flow): remove it so setup can run."""
    with factory() as s, s.begin():
        s.execute(delete(AuthSession))
        s.execute(delete(OwnerAccount))


def wipe_research(factory: sessionmaker[Session]) -> None:
    """Remove the public demo research rows (synthetic issuers/series) and all runs."""
    with factory() as s, s.begin():
        s.execute(delete(ResearchRun))
        accessions = select(Filing.accession).where(Filing.cik.in_(DEMO_CIKS))
        revisions = select(FilingRevision.id).where(FilingRevision.accession.in_(accessions))
        s.execute(delete(Chunk).where(Chunk.filing_revision_id.in_(revisions)))
        s.execute(delete(Fact).where(Fact.cik.in_(DEMO_CIKS)))
        s.execute(delete(FilingRevision).where(FilingRevision.accession.in_(accessions)))
        s.execute(delete(Filing).where(Filing.cik.in_(DEMO_CIKS)))
        s.execute(delete(Issuer).where(Issuer.cik.in_(DEMO_CIKS)))
        s.execute(delete(Watchlist))
        s.execute(delete(SourceCache))
        s.execute(delete(MacroObservation).where(MacroObservation.series_id.in_(DEMO_SERIES)))
        s.execute(delete(MacroSeries).where(MacroSeries.series_id.in_(DEMO_SERIES)))
