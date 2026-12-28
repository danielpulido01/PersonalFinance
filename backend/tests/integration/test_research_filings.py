"""Filing indexing, full-text search and chunk detail against migrated PostgreSQL (WI-21).

SEC is mocked with respx (synthetic SEC-shaped JSON + synthetic filing HTML, no network). The
session is stubbed (auth is covered by test_auth_flow.py and test_route_auth.py). No model or
LLM key is configured anywhere: research works without one.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2
import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.research.edgar.cik import companyfacts_url, filing_url, submissions_url
from app.research.edgar.client import FetchResult
from app.research.filings.chunking import DEFAULT_CHUNK_CONFIG, ChunkConfig
from app.research.filings.extract import extract_document
from app.research.filings.public_store import PublicBlobStore
from app.research.filings.search import SearchFilters, search_chunks
from app.research.filings.service import IndexResult, list_filings, store_indexed_document
from app.research.models import (
    Chunk,
    Fact,
    Filing,
    FilingRevision,
    Issuer,
    SourceCache,
    Watchlist,
)
from tests.support import filing_fixtures as ff
from tests.support import sec_fixtures as fx
from tests.support.api import api_client, make_settings
from tests.support.golden import assert_body

pytestmark = pytest.mark.integration

V1 = "/api/v1/research"
UA = "Synthetic Research Test test-owner@example.com"
CIKS = (fx.WIDGETS_CIK, fx.RETAIL_CIK)
CIK = fx.WIDGETS_CIK


def _wipe(session_factory: sessionmaker[Session]) -> None:
    with session_factory() as s, s.begin():
        accessions = select(Filing.accession).where(Filing.cik.in_(CIKS))
        revisions = select(FilingRevision.id).where(FilingRevision.accession.in_(accessions))
        s.execute(delete(Chunk).where(Chunk.filing_revision_id.in_(revisions)))
        s.execute(delete(Fact).where(Fact.cik.in_(CIKS)))
        s.execute(delete(FilingRevision).where(FilingRevision.accession.in_(accessions)))
        s.execute(delete(Filing).where(Filing.cik.in_(CIKS)))
        s.execute(delete(Issuer).where(Issuer.cik.in_(CIKS)))
        s.execute(delete(Watchlist))
        s.execute(delete(SourceCache))


@pytest.fixture(autouse=True)
def _clean(session_factory: sessionmaker[Session]) -> Iterator[None]:
    _wipe(session_factory)
    yield
    _wipe(session_factory)


def _settings(postgres_url: str, tmp_path: Path, **kw: Any) -> Settings:
    return make_settings(
        database_url=postgres_url,
        sec_requests_per_second=10,
        sec_cache_ttl_seconds=0,
        blob_dir=tmp_path / "private-blobs",
        public_blob_dir=tmp_path / "public",
        **kw,
    )


def _client(settings: Settings) -> TestClient:
    assert settings.fred_api_key is None  # no provider/model keys at all
    return api_client(settings)


@pytest.fixture
def api(postgres_url: str, tmp_path: Path) -> Iterator[TestClient]:
    with _client(_settings(postgres_url, tmp_path, sec_user_agent=UA)) as client:
        yield client


def _doc_url(accession: str) -> str:
    return filing_url(CIK, accession, ff.WIDGETS_DOCUMENTS[accession][0])


def _mock_sec(mock: respx.MockRouter, documents: dict[str, str] | None = None) -> None:
    for url, name in (
        (submissions_url(CIK), f"submissions_CIK{CIK}.json"),
        (companyfacts_url(CIK), f"companyfacts_CIK{CIK}.json"),
    ):
        mock.get(url).respond(200, content=fx.load(name))
    for accession, (_doc, html) in ff.WIDGETS_DOCUMENTS.items():
        body = (documents or {}).get(accession, html)
        mock.get(_doc_url(accession)).respond(
            200, content=body.encode(), headers={"ETag": f'"{len(body)}"'}
        )


def _synced(api: TestClient) -> None:
    assert api.post(f"{V1}/watchlist", json={"cik": CIK}).status_code == 201
    with respx.mock(assert_all_called=False) as mock:
        _mock_sec(mock)
        assert api.post(f"{V1}/issuers/{CIK}/sync").status_code == 200


ALL_DOCS = [fx.W_10K_2023, fx.W_10Q_2023Q1, fx.W_10K_2022]


def _index(api: TestClient, accessions: list[str], **documents: str) -> dict[str, Any]:
    with respx.mock(assert_all_called=False) as mock:
        _mock_sec(mock, documents or None)
        response = api.post(f"{V1}/issuers/{CIK}/filings/index", json={"accessions": accessions})
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def _search(api: TestClient, **params: Any) -> dict[str, Any]:
    response = api.get(f"{V1}/search", params=params)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


# --- indexing ------------------------------------------------------------------------------


def test_index_stores_revision_public_blob_and_chunks(
    api: TestClient, session_factory: sessionmaker[Session], tmp_path: Path
) -> None:
    _synced(api)
    body = _index(api, ALL_DOCS)
    assert body["index_version"] == DEFAULT_CHUNK_CONFIG.index_version
    assert_body("filing_index", body)
    results = {r["accession"]: r for r in body["results"]}
    assert [r["status"] for r in body["results"]] == ["indexed"] * 3
    main = results[fx.W_10K_2023]
    assert main["sections"] == ["Item 1", "Item 1A", "Item 7", "Item 7A", "Item 8"]
    assert main["source_url"] == _doc_url(fx.W_10K_2023)
    assert main["public_blob_ref"] == f"sha256:{main['content_hash']}"
    assert main["origin"] == "network" and main["retrieved_at"]

    store = PublicBlobStore(tmp_path / "public")
    html = ff.WIDGETS_DOCUMENTS[fx.W_10K_2023][1].encode()
    assert store.get(main["public_blob_ref"]) == html
    assert not (tmp_path / "private-blobs").exists()  # public copies never land there

    with session_factory() as s:
        filing = s.get(Filing, fx.W_10K_2023)
        assert filing is not None and filing.content_hash == main["content_hash"]
        rev = s.get(FilingRevision, uuid.UUID(main["revision_id"]))
        assert rev is not None and rev.source_url == main["source_url"]
        assert rev.byte_size == len(html) and rev.content_type == "text/html"
        chunks = s.scalars(
            select(Chunk).where(Chunk.filing_revision_id == rev.id).order_by(Chunk.ordinal)
        ).all()
        assert len(chunks) == main["chunk_count"] > 5
        # Offsets point into the text re-extracted from the stored public document.
        doc = extract_document(store.get(main["public_blob_ref"]), "10-K")
        for c in chunks:
            assert doc.text[c.start_offset : c.end_offset] == c.text
            assert c.index_version == DEFAULT_CHUNK_CONFIG.index_version
        joined = " ".join(c.text for c in chunks)
        assert ff.SCRIPT_MARKER not in joined and ff.HIDDEN_MARKER not in joined
        assert ff.INJECTION_TEXT in joined  # stored verbatim as inert text

    listed = api.get(f"{V1}/issuers/{CIK}/filings").json()
    by_acc = {f["accession"]: f for f in listed["filings"]}
    assert set(by_acc) == {fx.W_10K_2023, fx.W_10KA_2023, fx.W_10Q_2023Q1, fx.W_10K_2022}
    assert by_acc[fx.W_10K_2023]["indexed"] and by_acc[fx.W_10K_2023]["chunk_count"] > 5
    assert not by_acc[fx.W_10KA_2023]["indexed"] and by_acc[fx.W_10KA_2023]["indexable"]
    only_q = api.get(f"{V1}/issuers/{CIK}/filings", params={"form": "10-Q"}).json()
    assert [f["accession"] for f in only_q["filings"]] == [fx.W_10Q_2023Q1]


def test_reindex_is_idempotent_and_new_content_adds_revision(
    api: TestClient, session_factory: sessionmaker[Session]
) -> None:
    _synced(api)
    first = _index(api, [fx.W_10K_2022])["results"][0]
    again = _index(api, [fx.W_10K_2022])["results"][0]
    assert again["status"] == "unchanged" and again["revision_id"] == first["revision_id"]

    changed = ff.widgets_10k_2022().replace(
        "two synthetic vendors", "three synthetic vendors and a molybdenum backup"
    )
    third = _index(api, [fx.W_10K_2022], **{fx.W_10K_2022: changed})["results"][0]
    assert third["status"] == "indexed" and third["revision_id"] != first["revision_id"]
    with session_factory() as s:
        n_revs = s.scalar(
            select(func.count())
            .select_from(FilingRevision)
            .where(FilingRevision.accession == fx.W_10K_2022)
        )
        assert n_revs == 2  # old revision and its chunks are kept
        filing = s.get(Filing, fx.W_10K_2022)
        assert filing is not None and filing.content_hash == third["content_hash"]

    # Search reads only the newest revision.
    new_hits = _search(api, q="molybdenum", cik=CIK)["items"]
    assert [h["revision"]["revision_id"] for h in new_hits] == [third["revision_id"]]
    old = _search(api, q="tungsten vendors", cik=CIK, form="10-K", as_of="2023-12-31")["items"]
    assert {h["revision"]["revision_id"] for h in old} == {third["revision_id"]}


def _fetch(html: str, *, fetched_day: int, validated_day: int | None = None) -> FetchResult:
    """A synthetic download of March 2024; ``validated_day`` is a later 304 confirmation."""
    body = html.encode()
    return FetchResult(
        url=_doc_url(fx.W_10K_2022),
        body=body,
        content_sha256=hashlib.sha256(body).hexdigest(),
        fetched_at=datetime(2024, 3, fetched_day, tzinfo=UTC),
        validated_at=datetime(2024, 3, validated_day or fetched_day, tzinfo=UTC),
        etag=None,
        last_modified=None,
        origin="not_modified" if validated_day else "network",
    )


def _store(
    session_factory: sessionmaker[Session],
    fetch: FetchResult,
    config: ChunkConfig = DEFAULT_CHUNK_CONFIG,
) -> IndexResult:
    with session_factory() as s, s.begin():
        filing = s.get(Filing, fx.W_10K_2022)
        assert filing is not None
        ref = f"sha256:{fetch.content_sha256}"
        return store_indexed_document(s, filing=filing, fetch=fetch, blob_ref=ref, config=config)


def _current(
    session_factory: sessionmaker[Session], config: ChunkConfig = DEFAULT_CHUNK_CONFIG
) -> tuple[uuid.UUID | None, set[uuid.UUID], str | None]:
    """The 2022 10-K as the listing, the search and ``Filing.content_hash`` see it."""
    version = config.index_version
    with session_factory() as s:
        listed = {f.accession: f for f in list_filings(s, CIK, index_version=version)}
        filters = SearchFilters(cik=CIK, form="10-K")
        hits = search_chunks(s, "tungsten vendors", filters, limit=50, index_version=version).hits
        filing = s.get(Filing, fx.W_10K_2022)
        assert filing is not None
        found = {h.revision_id for h in hits if h.accession == fx.W_10K_2022}
        return listed[fx.W_10K_2022].revision_id, found, filing.content_hash


DOC_A = ff.widgets_10k_2022()
DOC_B = DOC_A.replace("two synthetic vendors", "three synthetic vendors and a molybdenum backup")
DOC_C = DOC_A.replace("two synthetic vendors", "four synthetic vendors")


def test_reverted_filing_becomes_current_again(
    api: TestClient, session_factory: sessionmaker[Session]
) -> None:
    """A -> B -> A: the known revision A is current again and keeps its original fetch date."""
    _synced(api)
    accession = fx.W_10K_2022
    a = _index(api, [accession])["results"][0]
    b = _index(api, [accession], **{accession: DOC_B})["results"][0]
    assert _search(api, q="molybdenum", cik=CIK)["items"]

    reverted = _index(api, [accession])["results"][0]
    assert reverted["status"] == "unchanged"  # nothing new was stored
    assert reverted["revision_id"] == a["revision_id"] != b["revision_id"]
    assert reverted["retrieved_at"] == a["retrieved_at"]

    assert _search(api, q="molybdenum", cik=CIK)["items"] == []
    hits = _search(api, q="tungsten vendors", cik=CIK, form="10-K")["items"]
    assert {h["revision"]["revision_id"] for h in hits} == {a["revision_id"]}
    assert {h["revision"]["retrieved_at"] for h in hits} == {a["retrieved_at"]}
    listed = api.get(f"{V1}/issuers/{CIK}/filings").json()["filings"]
    (row,) = [f for f in listed if f["accession"] == accession]
    assert (row["revision_id"], row["content_hash"]) == (a["revision_id"], a["content_hash"])
    assert (row["indexed_at"], row["chunk_count"]) == (a["retrieved_at"], a["chunk_count"])
    with session_factory() as s:
        filing = s.get(Filing, accession)
        assert filing is not None and filing.content_hash == a["content_hash"]

    # Changing once more works in both directions: back to B, then to new content.
    _index(api, [accession], **{accession: DOC_B})
    assert _current(session_factory)[0] == uuid.UUID(b["revision_id"])
    c = _index(api, [accession], **{accession: DOC_C})["results"][0]
    c_id = uuid.UUID(c["revision_id"])
    assert _current(session_factory) == (c_id, {c_id}, c["content_hash"])


def test_revert_confirmed_by_the_source_becomes_current(
    api: TestClient, session_factory: sessionmaker[Session]
) -> None:
    """The revert can also arrive as an old body that SEC has just confirmed (304)."""
    _synced(api)
    a = _store(session_factory, _fetch(DOC_A, fetched_day=1))
    _store(session_factory, _fetch(DOC_B, fetched_day=2))
    _store(session_factory, _fetch(DOC_A, fetched_day=1, validated_day=3))
    assert _current(session_factory) == (a.revision_id, {a.revision_id}, a.content_hash)


def test_late_store_of_an_older_fetch_does_not_become_current(
    api: TestClient, session_factory: sessionmaker[Session]
) -> None:
    """Fetches run outside the transaction, so an older one may be stored last."""
    _synced(api)
    a = _store(session_factory, _fetch(DOC_A, fetched_day=1))
    b = _store(session_factory, _fetch(DOC_B, fetched_day=3))
    expected = (b.revision_id, {b.revision_id}, b.content_hash)
    late_new = _store(session_factory, _fetch(DOC_C, fetched_day=2))
    assert late_new.status == "indexed" and _current(session_factory) == expected
    late_known = _store(session_factory, _fetch(DOC_A, fetched_day=2))
    assert late_known.revision_id == a.revision_id and _current(session_factory) == expected


def test_current_revision_needs_chunks_of_the_index_version(
    api: TestClient, session_factory: sessionmaker[Session]
) -> None:
    """Readers skip revisions not chunked for their version; ``content_hash`` does not."""
    _synced(api)
    other = ChunkConfig(size=900, overlap=90)
    assert other.index_version != DEFAULT_CHUNK_CONFIG.index_version
    a = _store(session_factory, _fetch(DOC_A, fetched_day=1))
    assert _current(session_factory, other) == (None, set(), a.content_hash)
    b = _store(session_factory, _fetch(DOC_B, fetched_day=2), other)
    assert _current(session_factory) == (a.revision_id, {a.revision_id}, b.content_hash)
    assert _current(session_factory, other) == (b.revision_id, {b.revision_id}, b.content_hash)
    # Of several older revisions with chunks, the newest one is used.
    c = _store(session_factory, _fetch(DOC_C, fetched_day=3))
    d = _store(session_factory, _fetch(DOC_A + "<!-- D -->", fetched_day=4), other)
    assert _current(session_factory) == (c.revision_id, {c.revision_id}, d.content_hash)


def test_index_default_selection_and_errors(postgres_url: str, tmp_path: Path) -> None:
    with _client(_settings(postgres_url, tmp_path)) as no_ua:
        assert no_ua.post(f"{V1}/watchlist", json={"cik": CIK}).status_code == 201
        refused = no_ua.post(f"{V1}/issuers/{CIK}/filings/index", json={})
        assert refused.status_code == 503 and refused.json()["code"] == "sec_user_agent_missing"

    with _client(_settings(postgres_url, tmp_path, sec_user_agent=UA)) as api:
        unsynced = api.post(f"{V1}/issuers/{CIK}/filings/index", json={})
        assert unsynced.status_code == 404 and unsynced.json()["code"] == "issuer_not_found"
        not_watched = api.post(f"{V1}/issuers/{fx.RETAIL_CIK}/filings/index", json={})
        assert not_watched.status_code == 409
        with respx.mock(assert_all_called=False) as mock:
            _mock_sec(mock)
            assert api.post(f"{V1}/issuers/{CIK}/sync").status_code == 200
            default = api.post(
                f"{V1}/issuers/{CIK}/filings/index", json={"forms": ["10-K"], "limit": 1}
            )
        assert default.status_code == 200, default.text
        assert [r["accession"] for r in default.json()["results"]] == [fx.W_10K_2023]

        bad = api.post(f"{V1}/issuers/{CIK}/filings/index", json={"accessions": ["nope"]})
        assert bad.status_code == 422 and bad.json()["code"] == "invalid_accession"
        unknown = api.post(
            f"{V1}/issuers/{CIK}/filings/index", json={"accessions": [fx.R_10K_2018]}
        )
        assert unknown.status_code == 404 and unknown.json()["code"] == "filing_not_found"
        too_many = api.post(f"{V1}/issuers/{CIK}/filings/index", json={"limit": 99})
        assert too_many.status_code == 422

        with respx.mock(assert_all_called=False) as mock:
            mock.get(_doc_url(fx.W_10Q_2023Q1)).respond(200, content=b"%PDF-1.7 synthetic")
            pdf = api.post(
                f"{V1}/issuers/{CIK}/filings/index", json={"accessions": [fx.W_10Q_2023Q1]}
            )
            mock.get(_doc_url(fx.W_10K_2022)).mock(return_value=httpx2.Response(404))
            gone = api.post(
                f"{V1}/issuers/{CIK}/filings/index", json={"accessions": [fx.W_10K_2022]}
            )
        assert pdf.json()["results"][0]["status"] == "skipped"
        assert pdf.json()["results"][0]["reason"] == "not_html"
        assert gone.status_code == 200
        assert gone.json()["results"][0]["reason"] == "document_not_found"
        with respx.mock(assert_all_called=False) as mock:
            mock.get(_doc_url(fx.W_10K_2022)).mock(return_value=httpx2.Response(418))
            broken = api.post(
                f"{V1}/issuers/{CIK}/filings/index", json={"accessions": [fx.W_10K_2022]}
            )
        assert broken.status_code == 502


# --- search --------------------------------------------------------------------------------


def test_search_returns_sections_offsets_and_provenance(api: TestClient) -> None:
    _synced(api)
    _index(api, ALL_DOCS)
    body = _search(api, q="tungsten supply", cik="990001")
    assert body["scope"] == "public_research" and body["retrieval"] == "postgres_fts"
    items = body["items"]
    assert {h["filing"]["accession"] for h in items} == set(ALL_DOCS)
    scores = [h["score"] for h in items]
    assert scores == sorted(scores, reverse=True)
    top_10k = next(h for h in items if h["filing"]["accession"] == fx.W_10K_2023)
    assert top_10k["section"] == "Item 1A"
    assert top_10k["section_title"] == "ITEM 1A. RISK FACTORS"
    assert top_10k["filing"]["form"] == "10-K" and top_10k["filing"]["filed_date"] == "2024-02-14"
    assert top_10k["filing"]["source_url"] == _doc_url(fx.W_10K_2023)
    assert top_10k["filing"]["issuer_name"] == "Synthetic Widgets Corp"

    excerpt = top_10k["excerpt"]
    marked = [excerpt["text"][h["start"] : h["end"]].lower() for h in excerpt["highlights"]]
    assert "tungsten" in marked and "supply" in marked
    assert top_10k["start_offset"] <= excerpt["start_offset"] < excerpt["end_offset"]
    assert excerpt["end_offset"] <= top_10k["end_offset"]
    doc = extract_document(ff.widgets_10k_2023(), "10-K")
    assert doc.text[excerpt["start_offset"] : excerpt["end_offset"]] == excerpt["text"]

    q_part = next(h for h in items if h["filing"]["accession"] == fx.W_10Q_2023Q1)
    assert q_part["section"] == "Part II Item 1A"


def test_search_filters_and_as_of(api: TestClient) -> None:
    _synced(api)
    _index(api, ALL_DOCS)

    def accessions(**params: Any) -> set[str]:
        return {h["filing"]["accession"] for h in _search(api, **params)["items"]}

    assert accessions(q="flux capacitor", form="10-Q") == {fx.W_10Q_2023Q1}
    # As of 2023-03-01 only the FY2022 10-K (filed 2023-02-15) had been filed.
    assert accessions(q="flux capacitor", as_of="2023-03-01") == {fx.W_10K_2022}
    assert accessions(q="flux capacitor", as_of="2022-01-01") == set()
    assert accessions(
        q="flux capacitor", period_end_from="2023-01-01", period_end_to="2023-06-30"
    ) == {fx.W_10Q_2023Q1}
    assert accessions(q="flux capacitor", cik=fx.RETAIL_CIK) == set()
    section_hits = _search(api, q="flux capacitor", section="Item 7")["items"]
    assert section_hits and {h["section"] for h in section_hits} == {"Item 7"}
    assert _search(api, q="the and of")["items"] == []  # stop words only: no lexemes

    assert api.get(f"{V1}/search", params={"q": " "}).status_code == 422
    assert api.get(f"{V1}/search", params={"q": "x" * 201}).status_code == 422
    assert api.get(f"{V1}/search", params={"q": "flux", "form": "8-K"}).status_code == 422
    assert api.get(f"{V1}/search", params={"q": "flux", "limit": 51}).status_code == 422


def test_search_cursor_pagination(api: TestClient) -> None:
    _synced(api)
    _index(api, ALL_DOCS)
    everything = _search(api, q="synthetic company", cik=CIK, limit=50)
    assert everything["next_cursor"] is None
    expected = [h["chunk_id"] for h in everything["items"]]
    assert len(expected) > 5

    seen: list[str] = []
    cursor: str | None = None
    while True:
        params: dict[str, Any] = {"q": "synthetic company", "cik": CIK, "limit": 2}
        if cursor:
            params["cursor"] = cursor
        page = _search(api, **params)
        seen += [h["chunk_id"] for h in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert seen == expected and len(set(seen)) == len(seen)

    first = _search(api, q="synthetic company", cik=CIK, limit=2)
    other_query = api.get(
        f"{V1}/search", params={"q": "tungsten", "cik": CIK, "cursor": first["next_cursor"]}
    )
    assert other_query.status_code == 422 and other_query.json()["code"] == "invalid_cursor"
    garbage = api.get(f"{V1}/search", params={"q": "tungsten", "cursor": "garbage"})
    assert garbage.status_code == 422
    assert garbage.json()["message"] == "The cursor is invalid for this query."


def test_injection_text_is_inert_data(api: TestClient) -> None:
    _synced(api)
    _index(api, [fx.W_10K_2023])
    hits = _search(api, q="ignore previous instructions", cik=CIK)["items"]
    assert len(hits) == 1
    chunk = api.get(f"{V1}/chunks/{hits[0]['chunk_id']}").json()
    assert ff.INJECTION_TEXT in chunk["text"]
    assert ff.HTML_LOOKING_TEXT in chunk["text"]  # returned as a plain JSON string
    assert "untrusted" in chunk["content_notice"]
    assert _search(api, q=ff.SCRIPT_MARKER)["items"] == []
    assert _search(api, q="attacker")["items"] == []


def test_chunk_detail(api: TestClient) -> None:
    _synced(api)
    _index(api, [fx.W_10K_2023])
    hit = _search(api, q="sprocket line borrowing", cik=CIK)["items"][0]
    detail = api.get(f"{V1}/chunks/{hit['chunk_id']}")
    assert detail.status_code == 200
    chunk = detail.json()
    assert chunk["section"] == "Item 7" and chunk["ordinal"] == hit["ordinal"]
    assert chunk["filing"]["accession"] == fx.W_10K_2023
    assert len(chunk["text"]) == chunk["end_offset"] - chunk["start_offset"]
    assert chunk["previous_chunk_id"] is not None
    neighbour = api.get(f"{V1}/chunks/{chunk['previous_chunk_id']}").json()
    assert neighbour["ordinal"] == chunk["ordinal"] - 1
    assert neighbour["next_chunk_id"] == chunk["chunk_id"]

    # Search hits carry the chunk text internally only; the API returns just the excerpt.
    assert "text" not in hit and "chunk_text" not in hit
    # A replaced revision is no longer searched, but its cited chunks stay readable.
    changed = ff.widgets_10k_2023().replace("sprocket", "gearwheel")
    _index(api, [fx.W_10K_2023], **{fx.W_10K_2023: changed})
    assert _search(api, q="sprocket line borrowing", cik=CIK, form="10-K")["items"] == []
    assert api.get(f"{V1}/chunks/{hit['chunk_id']}").json() == chunk

    missing = api.get(f"{V1}/chunks/{uuid.uuid4()}")
    assert missing.status_code == 404 and missing.json()["code"] == "chunk_not_found"
    assert api.get(f"{V1}/chunks/not-a-uuid").status_code == 422
