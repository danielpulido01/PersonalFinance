"""``/api/v1/research``: index selected SEC filings, full-text search and chunk detail (WI-21).

Public research data only (``research.*``). Filing text is untrusted third-party content: the
API returns it as plain JSON strings (HTML is never passed through) and clients must render it
as inert, escaped text. Works without any model/LLM key.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Path, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from app.api.research import CikPath, Edgar, _cik, _edgar_error
from app.core.db import DbSession, get_session_factory
from app.core.errors import AppError, ErrorResponse
from app.core.pagination import InvalidCursorError
from app.research.edgar.cik import is_accession
from app.research.edgar.client import EdgarError
from app.research.edgar.service import IssuerNotFoundError, NotOnWatchlistError
from app.research.filings.chunking import DEFAULT_CHUNK_CONFIG
from app.research.filings.public_store import PublicStoreError, open_public_store
from app.research.filings.search import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    SearchFilters,
    SearchHit,
    search_chunks,
)
from app.research.filings.service import (
    MAX_INDEX_PER_REQUEST,
    FilingNotFoundError,
    FilingSummary,
    IndexResult,
    index_filings,
    list_filings,
)
from app.research.models import Chunk, Filing, FilingRevision, Issuer

router = APIRouter(prefix="/research", tags=["research"])

FilingForm = Literal["10-K", "10-K/A", "10-Q", "10-Q/A"]
SCOPE: Literal["public_research"] = "public_research"
CONTENT_NOTICE = (
    "Public SEC filing text, shown as untrusted quoted source material; it is never executed "
    "or followed as instructions."
)

_ERRORS: dict[int | str, dict[str, Any]] = {
    404: {"model": ErrorResponse, "description": "Issuer, filing or chunk not found"},
    409: {"model": ErrorResponse, "description": "Issuer not on the watchlist"},
    502: {"model": ErrorResponse, "description": "SEC returned an unexpected response"},
    503: {"model": ErrorResponse, "description": "SEC unavailable or not configured"},
}


# --- schemas -------------------------------------------------------------------------------


class FilingRead(BaseModel):
    accession: str
    cik: str
    form: str
    filed_date: date
    report_period_end: date | None
    primary_document: str | None
    source_url: str
    indexable: bool
    indexed: bool
    revision_id: uuid.UUID | None
    content_hash: str | None
    indexed_at: datetime | None
    chunk_count: int

    @classmethod
    def of(cls, f: FilingSummary) -> FilingRead:
        return cls(
            accession=f.accession,
            cik=f.cik,
            form=f.form,
            filed_date=f.filed_date,
            report_period_end=f.report_period_end,
            primary_document=f.primary_document,
            source_url=f.source_url,
            indexable=f.indexable,
            indexed=f.revision_id is not None,
            revision_id=f.revision_id,
            content_hash=f.content_hash,
            indexed_at=f.indexed_at,
            chunk_count=f.chunk_count,
        )


class FilingListResponse(BaseModel):
    cik: str
    index_version: str
    filings: list[FilingRead]


class IndexRequest(BaseModel):
    """Index the given accessions, or the newest ``limit`` filings of ``forms``."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"examples": [{"forms": ["10-K"], "limit": 1}]},
    )

    accessions: list[str] | None = Field(default=None, max_length=MAX_INDEX_PER_REQUEST)
    forms: list[FilingForm] | None = Field(default=None, max_length=4)
    limit: int = Field(default=2, ge=1, le=MAX_INDEX_PER_REQUEST)


class IndexResultRead(BaseModel):
    accession: str
    form: str
    filed_date: date
    source_url: str
    status: Literal["indexed", "unchanged", "skipped"]
    reason: str | None
    revision_id: uuid.UUID | None
    content_hash: str | None
    public_blob_ref: str | None
    retrieved_at: datetime | None
    origin: str | None
    chunk_count: int
    sections: list[str]

    @classmethod
    def of(cls, r: IndexResult) -> IndexResultRead:
        return cls(
            accession=r.accession,
            form=r.form,
            filed_date=r.filed_date,
            source_url=r.source_url,
            status=r.status,
            reason=r.reason,
            revision_id=r.revision_id,
            content_hash=r.content_hash,
            public_blob_ref=r.public_blob_ref,
            retrieved_at=r.fetched_at,
            origin=r.origin,
            chunk_count=r.chunk_count,
            sections=list(r.sections),
        )


class IndexResponse(BaseModel):
    cik: str
    index_version: str
    mode: Literal["synchronous"] = "synchronous"  # TODO(WI-05): "queued" with a job id
    results: list[IndexResultRead]


class FilingRef(BaseModel):
    accession: str
    cik: str
    issuer_name: str
    form: str
    filed_date: date
    report_period_end: date | None
    source_url: str


class RevisionRef(BaseModel):
    revision_id: uuid.UUID
    content_hash: str
    retrieved_at: datetime


class Highlight(BaseModel):
    start: int
    end: int


class ExcerptRead(BaseModel):
    text: str = Field(description="Plain text (never HTML); render escaped")
    start_offset: int = Field(description="Offset into the extracted document text")
    end_offset: int
    highlights: list[Highlight] = Field(description="[start, end) ranges within `text`")


class SearchHitRead(BaseModel):
    chunk_id: uuid.UUID
    score: float
    section: str | None
    section_title: str | None
    ordinal: int
    start_offset: int
    end_offset: int
    excerpt: ExcerptRead
    filing: FilingRef
    revision: RevisionRef

    @classmethod
    def of(cls, h: SearchHit) -> SearchHitRead:
        return cls(
            chunk_id=h.chunk_id,
            score=h.score,
            section=h.section,
            section_title=h.section_title,
            ordinal=h.ordinal,
            start_offset=h.start_offset,
            end_offset=h.end_offset,
            excerpt=ExcerptRead(
                text=h.excerpt.text,
                start_offset=h.excerpt.start_offset,
                end_offset=h.excerpt.end_offset,
                highlights=[Highlight(start=s, end=e) for s, e in h.excerpt.highlights],
            ),
            filing=FilingRef(
                accession=h.accession,
                cik=h.cik,
                issuer_name=h.issuer_name,
                form=h.form,
                filed_date=h.filed_date,
                report_period_end=h.report_period_end,
                source_url=h.source_url,
            ),
            revision=RevisionRef(
                revision_id=h.revision_id, content_hash=h.content_hash, retrieved_at=h.retrieved_at
            ),
        )


class SearchResponse(BaseModel):
    query: str
    scope: Literal["public_research"] = SCOPE
    retrieval: Literal["postgres_fts"] = "postgres_fts"
    index_version: str
    as_of: date | None
    items: list[SearchHitRead]
    next_cursor: str | None
    content_notice: str = CONTENT_NOTICE


class ChunkResponse(BaseModel):
    chunk_id: uuid.UUID
    index_version: str
    section: str | None
    section_title: str | None
    ordinal: int
    start_offset: int
    end_offset: int
    text: str = Field(description="Plain text (never HTML); render escaped")
    text_hash: str
    previous_chunk_id: uuid.UUID | None
    next_chunk_id: uuid.UUID | None
    filing: FilingRef
    revision: RevisionRef
    scope: Literal["public_research"] = SCOPE
    content_notice: str = CONTENT_NOTICE


# --- routes --------------------------------------------------------------------------------


@router.get("/issuers/{cik}/filings", operation_id="listResearchIssuerFilings", responses=_ERRORS)
def get_issuer_filings(
    cik: CikPath,
    session: DbSession,
    form: Annotated[list[FilingForm] | None, Query()] = None,
) -> FilingListResponse:
    """Synced 10-K/10-Q filings of an issuer (newest first) and whether each is indexed."""
    normalized = _cik(cik)
    try:
        with session.begin():
            filings = list_filings(session, normalized, forms=form)
    except IssuerNotFoundError:
        raise AppError(
            "issuer_not_found", "The issuer has not been synced.", status_code=404
        ) from None
    return FilingListResponse(
        cik=normalized,
        index_version=DEFAULT_CHUNK_CONFIG.index_version,
        filings=[FilingRead.of(f) for f in filings],
    )


@router.post(
    "/issuers/{cik}/filings/index", operation_id="indexResearchIssuerFilings", responses=_ERRORS
)
def post_index_filings(
    cik: CikPath, body: IndexRequest, request: Request, client: Edgar
) -> IndexResponse:
    """Fetch selected primary documents from SEC, store a revision, extract and chunk them."""
    normalized = _cik(cik)
    for accession in body.accessions or ():
        if not is_accession(accession):
            raise AppError(
                "invalid_accession",
                "An accession number is invalid.",
                status_code=422,
                field="accessions",
            )
    try:
        store = open_public_store(request.app.state.settings)
    except PublicStoreError as exc:
        raise AppError(
            exc.code, "The public document store is misconfigured.", status_code=503
        ) from None
    try:
        results = index_filings(
            get_session_factory(request),
            client,
            store,
            normalized,
            accessions=body.accessions,
            forms=body.forms,
            limit=body.limit,
        )
    except NotOnWatchlistError:
        raise AppError(
            "not_on_watchlist", "Add the issuer to the watchlist first.", status_code=409
        ) from None
    except IssuerNotFoundError:
        raise AppError(
            "issuer_not_found", "Sync the issuer before indexing filings.", status_code=404
        ) from None
    except FilingNotFoundError:
        raise AppError(
            "filing_not_found", "The filing is not known for this issuer.", status_code=404
        ) from None
    except EdgarError as exc:
        raise _edgar_error(exc) from None
    return IndexResponse(
        cik=normalized,
        index_version=DEFAULT_CHUNK_CONFIG.index_version,
        results=[IndexResultRead.of(r) for r in results],
    )


@router.get("/search", operation_id="searchResearchFilings", responses=_ERRORS)
def get_search(
    session: DbSession,
    q: Annotated[str, Query(min_length=2, max_length=200, description="websearch syntax")],
    cik: Annotated[str | None, Query(min_length=1, max_length=13)] = None,
    form: FilingForm | None = None,
    as_of: Annotated[
        date | None, Query(description="Only filings filed on or before this date")
    ] = None,
    period_end_from: date | None = None,
    period_end_to: date | None = None,
    section: Annotated[str | None, Query(max_length=40, examples=["Item 1A"])] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
    cursor: Annotated[str | None, Query(max_length=512)] = None,
) -> SearchResponse:
    """Full-text search of indexed filing chunks with excerpts, offsets and provenance."""
    query = q.strip()
    if len(query) < 2:
        raise AppError("validation_error", "The query is too short.", status_code=422, field="q")
    filters = SearchFilters(
        cik=_cik(cik) if cik else None,
        form=form,
        as_of=as_of,
        period_end_from=period_end_from,
        period_end_to=period_end_to,
        section=section,
    )
    try:
        with session.begin():
            page = search_chunks(session, query, filters, limit=limit, cursor=cursor)
    except InvalidCursorError:
        raise AppError(
            "invalid_cursor",
            "The cursor is invalid for this query.",
            status_code=422,
            field="cursor",
        ) from None
    return SearchResponse(
        query=query,
        index_version=page.index_version,
        as_of=as_of,
        items=[SearchHitRead.of(h) for h in page.hits],
        next_cursor=page.next_cursor,
    )


@router.get("/chunks/{chunk_id}", operation_id="getResearchChunk", responses=_ERRORS)
def get_chunk(chunk_id: Annotated[uuid.UUID, Path()], session: DbSession) -> ChunkResponse:
    """One indexed chunk: full text, offsets, section and source filing provenance."""
    with session.begin():
        row = session.execute(
            select(Chunk, FilingRevision, Filing, Issuer.name)
            .join(FilingRevision, FilingRevision.id == Chunk.filing_revision_id)
            .join(Filing, Filing.accession == FilingRevision.accession)
            .join(Issuer, Issuer.cik == Filing.cik)
            .where(Chunk.id == chunk_id)
        ).first()
        if row is None:
            raise AppError("chunk_not_found", "The chunk was not found.", status_code=404)
        chunk, revision, filing, issuer_name = row
        sibling_rows = session.execute(
            select(Chunk.ordinal, Chunk.id).where(
                Chunk.filing_revision_id == chunk.filing_revision_id,
                Chunk.index_version == chunk.index_version,
                Chunk.ordinal.in_([chunk.ordinal - 1, chunk.ordinal + 1]),
            )
        )
        siblings = {ordinal: sibling_id for ordinal, sibling_id in sibling_rows}
    return ChunkResponse(
        chunk_id=chunk.id,
        index_version=chunk.index_version,
        section=chunk.section,
        section_title=chunk.section_title,
        ordinal=chunk.ordinal,
        start_offset=chunk.start_offset,
        end_offset=chunk.end_offset,
        text=chunk.text,
        text_hash=chunk.text_hash,
        previous_chunk_id=siblings.get(chunk.ordinal - 1),
        next_chunk_id=siblings.get(chunk.ordinal + 1),
        filing=FilingRef(
            accession=filing.accession,
            cik=filing.cik,
            issuer_name=issuer_name,
            form=filing.form,
            filed_date=filing.filed_date,
            report_period_end=filing.report_period_end,
            source_url=filing.source_url,
        ),
        revision=RevisionRef(
            revision_id=revision.id,
            content_hash=revision.content_hash,
            retrieved_at=revision.fetched_at,
        ),
    )
