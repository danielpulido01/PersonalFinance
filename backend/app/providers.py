"""Outbound providers (ADR 006) and the Settings page lists that are built from them.

:data:`PROVIDERS` is the only place that names the external services the app may contact. A new
provider is one new entry; the outbound, secret and connector lists of ``GET /settings`` follow.
Secret *values* never leave this module: only whether a setting has one.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Final

from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.ingestion.enums import SourceType
from app.ingestion.ibkr_flex_client import flex_configured
from app.ingestion.ibkr_sync import SYNC_JOB_TYPE
from app.ingestion.models import ImportBatch, SourceEvent, SourceFile
from app.jobs.queue import latest_job
from app.market_data.models import FxRate, SecurityPrice
from app.research.assistant.provider import llm_configured
from app.research.edgar.cik import ALLOWED_HOSTS as SEC_HOSTS
from app.research.fred.client import FRED_HOST
from app.research.models import Issuer, MacroObservation, SourceCache

ANTHROPIC_HOST: Final = "api.anthropic.com"


class SecretStatus(BaseModel):
    name: str
    env_vars: list[str]
    configured: bool
    required_for: str
    guidance: str


class ConnectorFreshness(BaseModel):
    connector: str
    label: str
    records: int
    last_success_at: datetime | None
    latest_data_date: date | None
    scope: str = Field(description="private (this workspace) or public (shared reference data)")


@dataclass(frozen=True)
class SecretSpec:
    """One secret: the ``Settings`` fields that can hold it (any of them is enough)."""

    name: str
    fields: tuple[str, ...]
    guidance: str

    def status(self, settings: Settings, required_for: str) -> SecretStatus:
        return SecretStatus(
            name=self.name,
            env_vars=[f"WI_{field.upper()}" for field in self.fields],
            configured=any(bool(getattr(settings, field)) for field in self.fields),
            required_for=required_for,
            guidance=self.guidance,
        )


@dataclass(frozen=True)
class Provider:
    """An external service the app may contact."""

    key: str
    name: str
    purpose: str
    hosts: Callable[[Settings], frozenset[str]]
    is_configured: Callable[[Settings], bool]
    secrets: tuple[SecretSpec, ...]
    #: Freshness of the data stored from this provider; ``None`` when it supplies no data.
    freshness: Callable[[Session, uuid.UUID], ConnectorFreshness] | None


# ----------------------------------------------------------------------------- freshness


def _sec_freshness(db: Session, workspace_id: uuid.UUID) -> ConnectorFreshness:
    records, validated_at = db.execute(
        select(func.count(), func.max(SourceCache.validated_at))
    ).one()
    issuers = db.scalar(select(func.count()).select_from(Issuer)) or 0
    return ConnectorFreshness(
        connector="sec_edgar",
        label=f"SEC EDGAR ({issuers} issuers)",
        records=records,
        last_success_at=validated_at,
        latest_data_date=None,
        scope="public",
    )


def _fred_freshness(db: Session, workspace_id: uuid.UUID) -> ConnectorFreshness:
    records, retrieved_at, latest = db.execute(
        select(
            func.count(),
            func.max(MacroObservation.retrieved_at),
            func.max(MacroObservation.observation_date),
        )
    ).one()
    return ConnectorFreshness(
        connector="fred",
        label="FRED macro series",
        records=records,
        last_success_at=retrieved_at,
        latest_data_date=latest,
        scope="public",
    )


def _imports_freshness(db: Session, workspace_id: uuid.UUID, *, ibkr: bool) -> ConnectorFreshness:
    """Imported files: IBKR Flex statements, or every other statement."""
    is_ibkr_file = SourceFile.source_type == SourceType.IBKR_FLEX_XML
    records, imported_at = db.execute(
        select(func.count(), func.max(SourceFile.imported_at)).where(
            SourceFile.workspace_id == workspace_id, is_ibkr_file if ibkr else ~is_ibkr_file
        )
    ).one()
    from_ibkr = SourceEvent.import_batch_id.in_(
        select(ImportBatch.id)
        .join(SourceFile, SourceFile.id == ImportBatch.file_id)
        .where(ImportBatch.workspace_id == workspace_id, is_ibkr_file)
    )
    booked = db.scalar(
        select(func.max(SourceEvent.booked_date)).where(
            SourceEvent.workspace_id == workspace_id,
            from_ibkr if ibkr else or_(SourceEvent.import_batch_id.is_(None), ~from_ibkr),
        )
    )
    successes: list[datetime | None] = [imported_at]
    if ibkr:
        # A sync that fetched an already stored statement adds no file, but it did succeed.
        job = latest_job(db, workspace_id, SYNC_JOB_TYPE, succeeded=True)
        successes.append(job.finished_at if job else None)
    return ConnectorFreshness(
        connector="ibkr_flex" if ibkr else "statement_imports",
        label="IBKR Flex statements (sync and XML upload)"
        if ibkr
        else "Statement imports (CSV/XLSX)",
        records=records,
        last_success_at=max((t for t in successes if t is not None), default=None),
        latest_data_date=booked,
        scope="private",
    )


def _ibkr_freshness(db: Session, workspace_id: uuid.UUID) -> ConnectorFreshness:
    return _imports_freshness(db, workspace_id, ibkr=True)


def _fx_freshness(db: Session) -> ConnectorFreshness:
    records, retrieved_at, latest = db.execute(
        select(func.count(), func.max(FxRate.retrieved_at), func.max(FxRate.rate_date))
    ).one()
    return ConnectorFreshness(
        connector="fx_rates",
        label="USD/CRC and other FX rates",
        records=records,
        last_success_at=retrieved_at,
        latest_data_date=latest,
        scope="public",
    )


def _price_freshness(db: Session) -> ConnectorFreshness:
    records, retrieved_at, latest = db.execute(
        select(
            func.count(), func.max(SecurityPrice.retrieved_at), func.max(SecurityPrice.price_date)
        )
    ).one()
    return ConnectorFreshness(
        connector="security_prices",
        label="Security prices",
        records=records,
        last_success_at=retrieved_at,
        latest_data_date=latest,
        scope="public",
    )


# ----------------------------------------------------------------------------- the table

PROVIDERS: Final[tuple[Provider, ...]] = (
    Provider(
        key="sec_edgar",
        name="SEC EDGAR",
        purpose="SEC EDGAR sync (public data)",
        hosts=lambda settings: SEC_HOSTS,
        is_configured=lambda settings: bool(settings.sec_user_agent),
        secrets=(
            SecretSpec(
                name="SEC User-Agent",
                fields=("sec_user_agent",),
                guidance=(
                    "A descriptive User-Agent with a contact e-mail, per SEC fair-access rules."
                ),
            ),
        ),
        freshness=_sec_freshness,
    ),
    Provider(
        key="fred",
        name="FRED",
        purpose="Macro series sync (public data)",
        hosts=lambda settings: frozenset({FRED_HOST}),
        is_configured=lambda settings: settings.fred_api_key is not None,
        secrets=(
            SecretSpec(
                name="FRED API key",
                fields=("fred_api_key",),
                guidance="Free key from the St. Louis Fed; set it in the untracked .env file.",
            ),
        ),
        freshness=_fred_freshness,
    ),
    Provider(
        key="ibkr_flex",
        name="IBKR Flex",
        purpose="IBKR statement sync (read-only; XML upload works without it)",
        hosts=lambda settings: frozenset(settings.ibkr_flex_allowed_hosts),
        is_configured=flex_configured,
        secrets=(
            SecretSpec(
                name="IBKR Flex token",
                fields=("ibkr_flex_token_file", "ibkr_flex_token"),
                guidance=(
                    "Create it in IBKR Client Portal. Prefer WI_IBKR_FLEX_TOKEN_FILE, a file "
                    "outside the repository, the database and backups."
                ),
            ),
            SecretSpec(
                name="IBKR Flex query ID",
                fields=("ibkr_flex_query_id",),
                guidance="The ID of your Activity Flex Query; the sync also needs the token.",
            ),
        ),
        freshness=_ibkr_freshness,
    ),
    Provider(
        key="anthropic",
        name="Anthropic (optional model)",
        purpose="Optional research model (receives public evidence only)",
        hosts=lambda settings: frozenset({ANTHROPIC_HOST}),
        is_configured=llm_configured,
        secrets=(
            SecretSpec(
                name="Anthropic API key",
                fields=("anthropic_api_key",),
                guidance="Used only when WI_RESEARCH_LLM_ENABLED=true; off by default.",
            ),
        ),
        freshness=None,
    ),
)


# ----------------------------------------------------------------------------- Settings lists


def outbound_provider_names(settings: Settings) -> list[str]:
    """Providers the app may contact with the current configuration."""
    return [p.name for p in PROVIDERS if p.is_configured(settings)]


def secret_statuses(settings: Settings) -> list[SecretStatus]:
    """The app's own keys, then every provider secret, configured or not."""
    own = [
        SecretSpec(
            name="Blob encryption key",
            fields=("blob_key_file", "blob_key"),
            guidance=(
                "Generate with scripts/generate_blob_key.py and point WI_BLOB_KEY_FILE at it. "
                "Keep it outside the blob directory, the database volume and backups."
            ),
        ).status(settings, "Statement uploads (encrypted raw sources)"),
        SecretSpec(
            name="Backup key",
            fields=("backup_key_file", "backup_key"),
            guidance=(
                "A SEPARATE key from the blob key (generate it the same way). Store a copy "
                "offline: without it a backup cannot be restored."
            ),
        ).status(settings, "Encrypted backups and restore"),
    ]
    return own + [s.status(settings, p.purpose) for p in PROVIDERS for s in p.secrets]


def connector_freshness(db: Session, workspace_id: uuid.UUID) -> list[ConnectorFreshness]:
    """Freshness of file-based sources, then of every provider that supplies data."""
    return [
        _imports_freshness(db, workspace_id, ibkr=False),
        _fx_freshness(db),
        _price_freshness(db),
        *(p.freshness(db, workspace_id) for p in PROVIDERS if p.freshness is not None),
    ]
