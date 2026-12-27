"""``/api/v1/research``: SEC watchlist, issuer sync and annual comparable facts (WI-19).

Public data only. Mounted on the authenticated ``api_v1`` router (session + CSRF), so the
owner's research activity is not exposed, but no private-schema data is read here.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Path, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.db import DbSession, get_session_factory
from app.core.errors import AppError, ErrorResponse
from app.core.money import DecimalStr
from app.research.edgar.cache import SqlResponseCache
from app.research.edgar.cik import InvalidCikError, companyfacts_url, normalize_cik
from app.research.edgar.client import (
    EdgarClient,
    EdgarConfigError,
    EdgarError,
    EdgarUnavailableError,
)
from app.research.edgar.metrics import (
    ANNUAL_FORMS,
    FactVersion,
    MetricSeries,
    ValueStatus,
)
from app.research.edgar.parse import SecPayloadError
from app.research.edgar.ratelimit import shared_sec_limiter
from app.research.edgar.service import (
    IssuerNotFoundError,
    NotOnWatchlistError,
    SyncReport,
    TickerNotFoundError,
    WatchlistEntry,
    WatchlistFullError,
    add_to_watchlist,
    issuer_annual_metrics,
    list_watchlist,
    resolve_ticker,
    sync_issuer,
)
from app.research.replay import replay_transport

router = APIRouter(prefix="/research", tags=["research"])

MetricKey = Literal["revenue", "net_income", "operating_cash_flow", "capex"]
CikPath = Annotated[
    str, Path(min_length=1, max_length=13, description="CIK (zero-padding optional)")
]


def _errors(*codes: int) -> dict[int | str, dict[str, Any]]:
    descriptions = {
        404: "Issuer not found / not synced",
        409: "Watchlist constraint",
        502: "SEC returned an unexpected response",
        503: "SEC unavailable or User-Agent not configured",
    }
    return {c: {"model": ErrorResponse, "description": descriptions[c]} for c in codes}


def _cik(value: str) -> str:
    try:
        return normalize_cik(value)
    except InvalidCikError:
        raise AppError("invalid_cik", "The CIK is invalid.", status_code=422, field="cik") from None


def build_edgar_client(settings: Settings, factory: sessionmaker[Session]) -> EdgarClient:
    """SEC client on the shared limiter and the DB response cache; 503 without a User-Agent."""
    try:
        return EdgarClient(
            user_agent=settings.sec_user_agent,
            cache=SqlResponseCache(factory),
            limiter=shared_sec_limiter(settings.sec_requests_per_second),
            cache_ttl=timedelta(seconds=settings.sec_cache_ttl_seconds),
            transport=replay_transport(settings.public_replay_dir),
        )
    except EdgarConfigError:
        raise AppError(
            "sec_user_agent_missing",
            "Set WI_SEC_USER_AGENT (descriptive name with a contact e-mail) to fetch SEC data.",
            status_code=503,
        ) from None


def get_edgar_client(
    request: Request,
    factory: Annotated[sessionmaker[Session], Depends(get_session_factory)],
) -> Iterator[EdgarClient]:
    with build_edgar_client(request.app.state.settings, factory) as client:
        yield client


Edgar = Annotated[EdgarClient, Depends(get_edgar_client)]


def _edgar_error(exc: EdgarError) -> AppError:
    if isinstance(exc, EdgarUnavailableError):
        return AppError(exc.code, "SEC is unavailable; try again later.", status_code=503)
    return AppError(exc.code, "SEC returned an unexpected response.", status_code=502)


# --- schemas -------------------------------------------------------------------------------


class WatchlistItem(BaseModel):
    cik: str
    ticker: str | None
    label: str | None
    added_at: datetime
    name: str | None
    last_synced_at: datetime | None

    @classmethod
    def of(cls, e: WatchlistEntry) -> WatchlistItem:
        return cls(
            cik=e.cik,
            ticker=e.ticker,
            label=e.label,
            added_at=e.added_at,
            name=e.name,
            last_synced_at=e.last_synced_at,
        )


class WatchlistAdd(BaseModel):
    model_config = ConfigDict(
        extra="forbid", json_schema_extra={"examples": [{"cik": "320193"}, {"ticker": "SYNW"}]}
    )

    cik: str | None = Field(default=None, min_length=1, max_length=13)
    ticker: str | None = Field(default=None, min_length=1, max_length=16)
    label: str | None = Field(default=None, max_length=120)

    @model_validator(mode="after")
    def _one_identifier(self) -> WatchlistAdd:
        if (self.cik is None) == (self.ticker is None):
            raise ValueError("give exactly one of cik or ticker")
        return self


class SourceProvenance(BaseModel):
    url: str
    content_sha256: str
    fetched_at: datetime
    validated_at: datetime
    etag: str | None
    last_modified: str | None
    origin: Literal["network", "not_modified", "cache"]


class SyncResponse(BaseModel):
    cik: str
    name: str
    mode: Literal["synchronous"] = "synchronous"  # TODO(WI-05): "queued" with a job id
    filings_seen: int
    filings_inserted: int
    facts_seen: int
    facts_inserted: int
    facts_skipped: int
    facts_other_forms: int
    facts_duplicate: int
    companyfacts_available: bool
    older_filing_pages_skipped: int
    sources: list[SourceProvenance]

    @classmethod
    def of(cls, r: SyncReport) -> SyncResponse:
        return cls(
            cik=r.cik,
            name=r.name,
            filings_seen=r.filings_seen,
            filings_inserted=r.filings_inserted,
            facts_seen=r.facts_seen,
            facts_inserted=r.facts_inserted,
            facts_skipped=r.facts_skipped,
            facts_other_forms=r.facts_other_forms,
            facts_duplicate=r.facts_duplicate,
            companyfacts_available=r.companyfacts_available,
            older_filing_pages_skipped=r.older_filing_pages_skipped,
            sources=[SourceProvenance.model_validate(s) for s in r.sources],
        )


class FactVersionRead(BaseModel):
    value: DecimalStr
    tag: str
    accession: str
    form: str
    filed: date
    fact_id: str | None
    filing_url: str | None

    @classmethod
    def of(cls, v: FactVersion | None) -> FactVersionRead | None:
        if v is None:
            return None
        return cls(
            value=v.value,
            tag=v.tag,
            accession=v.accession,
            form=v.form,
            filed=v.filed,
            fact_id=v.fact_id,
            filing_url=v.source_url,
        )


class AnnualValueRead(BaseModel):
    period_start: date
    period_end: date
    status: ValueStatus
    tag: str | None
    value: DecimalStr | None
    original: FactVersionRead | None
    latest: FactVersionRead | None
    restated: bool
    definition_changed: bool
    # A later filing reports this period only under another accepted tag of the metric; the
    # value shown may predate a restatement (see the metric's tag priority).
    newer_filing_under_other_tag: bool
    versions: list[FactVersionRead]
    reason: str | None


class MetricRead(BaseModel):
    metric: str
    label: str
    description: str
    taxonomy: str
    unit: str
    accepted_tags: list[str]
    status: ValueStatus
    reason: str | None
    values: list[AnnualValueRead]

    @classmethod
    def of(cls, s: MetricSeries) -> MetricRead:
        return cls(
            metric=s.metric.key,
            label=s.metric.label,
            description=s.metric.description,
            taxonomy=s.metric.taxonomy,
            unit=s.metric.unit,
            accepted_tags=list(s.metric.tags),
            status=s.status,
            reason=s.reason,
            values=[
                AnnualValueRead(
                    period_start=v.period_start,
                    period_end=v.period_end,
                    status=v.status,
                    tag=v.tag,
                    value=v.value,
                    original=FactVersionRead.of(v.original),
                    latest=FactVersionRead.of(v.latest),
                    restated=v.restated,
                    definition_changed=v.definition_changed,
                    newer_filing_under_other_tag=v.newer_filing_under_other_tag,
                    versions=[x for x in map(FactVersionRead.of, v.versions) if x],
                    reason=v.reason,
                )
                for v in s.values
            ],
        )


class IssuerFactsResponse(BaseModel):
    cik: str
    name: str
    as_of: date | None
    annual_forms: list[str]
    fetched_at: datetime
    companyfacts_url: str
    source: dict[str, Any] | None
    metrics: list[MetricRead]


# --- routes --------------------------------------------------------------------------------


@router.get("/watchlist", operation_id="listResearchWatchlist")
def get_watchlist(session: DbSession) -> list[WatchlistItem]:
    with session.begin():
        return [WatchlistItem.of(e) for e in list_watchlist(session)]


@router.post(
    "/watchlist",
    operation_id="addResearchWatchlistIssuer",
    status_code=status.HTTP_201_CREATED,
    responses=_errors(404, 409, 502, 503),
)
def post_watchlist(
    body: WatchlistAdd, request: Request, response: Response, session: DbSession
) -> WatchlistItem:
    """Add an issuer by CIK, or by ticker (resolved through SEC ``company_tickers.json``)."""
    ticker: str | None = None
    if body.cik is not None:
        cik = _cik(body.cik)
    else:
        assert body.ticker is not None  # noqa: S101
        try:
            with build_edgar_client(
                request.app.state.settings, get_session_factory(request)
            ) as client:
                cik, _title = resolve_ticker(client, body.ticker)
            ticker = body.ticker.strip().upper()
        except SecPayloadError:  # a ValueError too, so it must be caught first
            raise AppError(
                "sec_bad_payload", "SEC returned an unexpected response.", status_code=502
            ) from None
        except ValueError:
            raise AppError(
                "invalid_ticker", "The ticker is invalid.", status_code=422, field="ticker"
            ) from None
        except TickerNotFoundError:
            raise AppError("ticker_not_found", "Unknown ticker.", status_code=404) from None
        except EdgarError as exc:
            raise _edgar_error(exc) from None
    try:
        with session.begin():
            entry, created = add_to_watchlist(session, cik=cik, ticker=ticker, label=body.label)
    except WatchlistFullError:
        raise AppError("watchlist_full", "The watchlist is full.", status_code=409) from None
    if not created:
        response.status_code = status.HTTP_200_OK
    return WatchlistItem.of(entry)


@router.post(
    "/issuers/{cik}/sync",
    operation_id="syncResearchIssuer",
    responses=_errors(404, 409, 502, 503),
)
def post_issuer_sync(cik: CikPath, request: Request, client: Edgar) -> SyncResponse:
    """Fetch SEC submissions + companyfacts for a watchlisted issuer and store them.

    Runs synchronously for now. TODO(WI-05): enqueue a job and return its id instead.
    """
    normalized = _cik(cik)
    try:
        report = sync_issuer(get_session_factory(request), client, normalized)
    except NotOnWatchlistError:
        raise AppError(
            "not_on_watchlist", "Add the issuer to the watchlist first.", status_code=409
        ) from None
    except IssuerNotFoundError:
        raise AppError("issuer_not_found", "SEC has no such issuer.", status_code=404) from None
    except EdgarError as exc:
        raise _edgar_error(exc) from None
    except SecPayloadError:  # SEC returned something not shaped like expected
        raise AppError(
            "sec_bad_payload", "SEC returned an unexpected response.", status_code=502
        ) from None
    return SyncResponse.of(report)


@router.get(
    "/issuers/{cik}/facts",
    operation_id="getResearchIssuerFacts",
    responses=_errors(404),
)
def get_issuer_facts(
    cik: CikPath,
    session: DbSession,
    metric: Annotated[MetricKey | None, Query(description="One metric; all when omitted")] = None,
    as_of: Annotated[
        date | None, Query(description="Only facts filed on or before this date")
    ] = None,
) -> IssuerFactsResponse:
    """Annual comparable US-GAAP metrics with original and restated values and provenance."""
    normalized = _cik(cik)
    try:
        with session.begin():
            issuer, series = issuer_annual_metrics(
                session, normalized, metrics=[metric] if metric else None, as_of=as_of
            )
    except IssuerNotFoundError:
        raise AppError(
            "issuer_not_found", "The issuer has not been synced.", status_code=404
        ) from None
    sources = issuer.metadata_.get("sources") if isinstance(issuer.metadata_, dict) else None
    return IssuerFactsResponse(
        cik=issuer.cik,
        name=issuer.name,
        as_of=as_of,
        annual_forms=sorted(ANNUAL_FORMS),
        fetched_at=issuer.fetched_at,
        companyfacts_url=companyfacts_url(issuer.cik),
        source=sources.get("companyfacts") if isinstance(sources, dict) else None,
        metrics=[MetricRead.of(s) for s in series],
    )
