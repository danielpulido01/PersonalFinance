"""Grounded public-only research answers against migrated PostgreSQL (WI-22).

SEC is mocked with respx (synthetic WI-19/WI-21 fixtures); FRED observations are inserted
directly (synthetic series ``SYNCPI``); the optional model is either a fake provider or the
real Anthropic adapter on an ``httpx2.MockTransport`` that records the outbound payload. No
network, no real key. The session is stubbed (auth is covered elsewhere).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx2
import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel, SecretStr
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.workspaces import create_workspace
from app.main import create_app
from app.research.assistant.evidence import MAX_PASSAGE_CHARS, gather_evidence
from app.research.assistant.provider import AnthropicProvider, ProviderResponse
from app.research.assistant.schemas import ParsedQuestion
from app.research.edgar.cik import companyfacts_url, filing_url, submissions_url
from app.research.models import (
    Chunk,
    Citation,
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
from tests.support import filing_fixtures as ff
from tests.support import sec_fixtures as fx
from tests.support.api import client_for, login_as, make_settings

pytestmark = pytest.mark.integration

V1 = "/api/v1/research"
UA = "Synthetic Research Test test-owner@example.com"
CIK = fx.WIDGETS_CIK
SERIES = "SYNCPI"
PRIVATE_MARKER = "zqprivateworkspacemarker"
FAKE_KEY = "sk-ant-synthetic-integration-key-0000"


def _wipe(factory: sessionmaker[Session]) -> None:
    with factory() as s, s.begin():
        s.execute(delete(ResearchRun))  # citations cascade
        accessions = select(Filing.accession).where(Filing.cik.in_([CIK, fx.RETAIL_CIK]))
        revisions = select(FilingRevision.id).where(FilingRevision.accession.in_(accessions))
        s.execute(delete(Chunk).where(Chunk.filing_revision_id.in_(revisions)))
        s.execute(delete(Fact).where(Fact.cik.in_([CIK, fx.RETAIL_CIK])))
        s.execute(delete(FilingRevision).where(FilingRevision.accession.in_(accessions)))
        s.execute(delete(Filing).where(Filing.cik.in_([CIK, fx.RETAIL_CIK])))
        s.execute(delete(Issuer).where(Issuer.cik.in_([CIK, fx.RETAIL_CIK])))
        s.execute(delete(Watchlist))
        s.execute(delete(SourceCache))
        s.execute(delete(MacroObservation).where(MacroObservation.series_id == SERIES))
        s.execute(delete(MacroSeries).where(MacroSeries.series_id == SERIES))


@pytest.fixture(autouse=True)
def _clean(session_factory: sessionmaker[Session]) -> Iterator[None]:
    _wipe(session_factory)
    yield
    _wipe(session_factory)


def _app(postgres_url: str, tmp_path: Path, **kw: Any) -> FastAPI:
    settings = make_settings(
        database_url=postgres_url,
        sec_user_agent=UA,
        sec_requests_per_second=10,
        sec_cache_ttl_seconds=0,
        blob_dir=tmp_path / "private-blobs",
        public_blob_dir=tmp_path / "public",
        **kw,
    )
    app = create_app(settings)
    login_as(app)
    return app


@pytest.fixture
def app(postgres_url: str, tmp_path: Path) -> FastAPI:
    return _app(postgres_url, tmp_path)


@pytest.fixture
def api(app: FastAPI) -> Iterator[TestClient]:
    with client_for(app) as client:
        yield client


def _mock_sec(mock: respx.MockRouter) -> None:
    mock.get(submissions_url(CIK)).respond(200, content=fx.load(f"submissions_CIK{CIK}.json"))
    mock.get(companyfacts_url(CIK)).respond(200, content=fx.load(f"companyfacts_CIK{CIK}.json"))
    for accession, (doc, html) in ff.WIDGETS_DOCUMENTS.items():
        mock.get(filing_url(CIK, accession, doc)).respond(200, content=html.encode())


def _seed_sec(api: TestClient, *, index: bool = False) -> None:
    assert api.post(f"{V1}/watchlist", json={"cik": CIK}).status_code == 201
    with respx.mock(assert_all_called=False) as mock:
        _mock_sec(mock)
        assert api.post(f"{V1}/issuers/{CIK}/sync").status_code == 200
        if index:
            response = api.post(
                f"{V1}/issuers/{CIK}/filings/index",
                json={"accessions": [fx.W_10K_2023, fx.W_10K_2022]},
            )
            assert response.status_code == 200, response.text


def _seed_macro(factory: sessionmaker[Session]) -> None:
    retrieved = datetime(2024, 3, 1, tzinfo=UTC)
    with factory() as s, s.begin():
        s.add(
            MacroSeries(
                series_id=SERIES,
                title="Synthetic consumer price index",
                units="Index 2000=100",
                frequency="Monthly",
                source_uri="https://fred.stlouisfed.org/series/SYNCPI",
            )
        )
        s.flush()
        rows = [
            # (observation, realtime_start, value) - synthetic values only.
            (date(2022, 12, 1), date(2023, 1, 12), "200.0"),
            (date(2023, 11, 1), date(2023, 12, 12), "208.5"),
            (date(2023, 12, 1), date(2024, 1, 11), "209.0"),
            (date(2023, 12, 1), date(2024, 2, 13), "210.0"),  # later vintage (revision)
        ]
        for obs, start, value in rows:
            s.add(
                MacroObservation(
                    series_id=SERIES,
                    observation_date=obs,
                    realtime_start=start,
                    realtime_end=date(9999, 12, 31),
                    value=Decimal(value),
                    retrieved_at=retrieved,
                    revision=1,
                )
            )


def _ask(api: TestClient, question: str, **kw: Any) -> dict[str, Any]:
    response = api.post(f"{V1}/ask", json={"question": question, **kw})
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


def _assert_ids_resolve(body: dict[str, Any]) -> None:
    answer = body["answer"]
    sources = {e["source_id"] for e in answer["evidence"]}
    calcs = {c["calculation_id"] for c in answer["calculations"]}
    for claim in answer["claims"]:
        assert claim["source_ids"] and set(claim["source_ids"]) <= sources
        assert set(claim["calculation_ids"]) <= calcs


# --- deterministic (no model) --------------------------------------------------------------


def test_numeric_answer_uses_latest_restated_fact_with_citations(
    api: TestClient, session_factory: sessionmaker[Session]
) -> None:
    _seed_sec(api)
    body = _ask(api, "What was Synthetic Widgets revenue in 2023?", as_of="2024-12-31")
    answer = body["answer"]
    assert body["model_available"] is False
    assert (answer["status"], answer["mode"], answer["scope"]) == (
        "answered",
        "template",
        "public_research",
    )
    assert answer["parsed"]["cik"] == CIK and answer["parsed"]["metric"] == "revenue"
    _assert_ids_resolve(body)
    latest, original = answer["evidence"]
    assert (latest["value"], latest["form"], latest["accession"]) == (
        "1150000000",
        "10-K/A",
        fx.W_10KA_2023,
    )
    assert (original["value"], original["form"]) == ("1200000000", "10-K")
    assert (latest["is_original"], original["is_original"]) == (False, True)
    assert "1,150,000,000 USD" in answer["claims"][0]["text"]
    assert any("restated" in item for item in answer["limitations"])
    assert answer["model"]["used"] is False

    # Point in time: before the 10-K/A was filed, the original 10-K value is the answer.
    early = _ask(api, "What was Synthetic Widgets revenue in 2023?", as_of="2024-03-01")
    assert [e["value"] for e in early["answer"]["evidence"]] == ["1200000000"]

    stored = api.get(f"{V1}/runs/{body['run_id']}")
    assert stored.status_code == 200
    assert stored.json()["answer"] == answer
    with session_factory() as s:
        run = s.get(ResearchRun, uuid.UUID(body["run_id"]))
        assert run is not None and run.status == "answered" and run.model_id is None
        assert run.question_redacted == "What was Synthetic Widgets revenue in 2023?"
        citations = s.scalars(select(Citation).where(Citation.run_id == run.id)).all()
        assert {c.source_kind for c in citations} == {"fact"}
        assert {str(c.fact_id) for c in citations} == {
            latest["fact_id"],
            original["fact_id"],
        }
        assert all(c.source_url and c.retrieval_date for c in citations)
    assert len(body["citations"]) == len(citations)


def test_comparison_has_deterministic_calculations(api: TestClient) -> None:
    _seed_sec(api)
    body = _ask(api, "How did SYNW net income change from 2022 to 2023?", as_of="2024-03-01")
    answer = body["answer"]
    _assert_ids_resolve(body)
    diff, pct = answer["calculations"]
    assert (diff["calculation_id"], diff["result"], diff["kind"]) == (
        "K1",
        "30000000",
        "difference",
    )
    assert (pct["calculation_id"], pct["result"], pct["unit"]) == ("K2", "25.00", "percent")
    final = answer["claims"][-1]
    assert final["calculation_ids"] == ["K1", "K2"]
    assert "30,000,000 USD (25.00%)" in final["text"]


def test_missing_values_are_unknown_not_zero(api: TestClient) -> None:
    _seed_sec(api)
    capex = _ask(api, "What were Synthetic Widgets capital expenditures in 2023?")
    assert capex["answer"]["status"] == "abstained" and capex["answer"]["claims"] == []
    assert capex["citations"] == []
    partial = _ask(
        api, "Compare Synthetic Widgets net income from 2021 to 2022", as_of="2024-03-01"
    )
    answer = partial["answer"]
    assert answer["status"] == "answered" and answer["calculations"] == []
    assert any("fiscal year 2021" in item and "not zero" in item for item in answer["limitations"])


def test_private_and_unsupported_questions_abstain(
    api: TestClient, session_factory: sessionmaker[Session]
) -> None:
    private = _ask(api, "What is my net worth across my checking account 123456789012?")
    answer = private["answer"]
    assert (answer["status"], answer["mode"]) == ("abstained", "abstention")
    assert answer["parsed"]["kind"] == "private"
    assert "123456789012" not in json.dumps(private)
    unsupported = _ask(api, "What is the revenue of an imaginary unlisted company?")
    assert unsupported["answer"]["status"] == "abstained"
    with session_factory() as s:
        questions = set(s.scalars(select(ResearchRun.question_redacted)))
        assert "[private question not stored]" in questions
        assert not any("checking" in q for q in questions)
        assert s.scalar(select(func.count()).select_from(Citation)) == 0


def test_narrative_without_model_returns_cited_passages(api: TestClient) -> None:
    _seed_sec(api, index=True)
    body = _ask(
        api,
        "What does Synthetic Widgets say about tungsten supply and previous instructions?",
        as_of="2024-12-31",
    )
    answer = body["answer"]
    assert (answer["status"], answer["mode"]) == ("evidence_only", "evidence")
    assert answer["claims"] == []
    assert answer["evidence"] and all(e["kind"] == "chunk" for e in answer["evidence"])
    first = answer["evidence"][0]
    assert first["accession"] in {fx.W_10K_2023, fx.W_10K_2022}
    assert first["section"] and first["quote"] and first["source_url"].startswith("https://")
    assert {c["claim_id"] for c in body["citations"]} == {"evidence"}
    assert all(c["chunk_id"] and c["filing_revision_id"] for c in body["citations"])
    # Injection text is only ever quoted data; nothing else happened.
    assert all(ff.SCRIPT_MARKER not in (e["quote"] or "") for e in answer["evidence"])


def test_narrative_passages_are_the_text_of_the_cited_chunks(
    api: TestClient, session_factory: sessionmaker[Session]
) -> None:
    _seed_sec(api, index=True)
    parsed = ParsedQuestion(
        kind="narrative", as_of=date(2024, 12, 31), cik=CIK, search_query="tungsten supply"
    )
    with session_factory() as s:
        packet = gather_evidence(s, parsed)
        assert packet.evidence and set(packet.passages) == set(packet.by_id())
        for ev in packet.evidence:
            chunk = s.get(Chunk, ev.chunk_id)
            assert chunk is not None
            assert packet.passages[ev.source_id] == chunk.text[:MAX_PASSAGE_CHARS]


def test_macro_point_in_time_with_vintage(
    api: TestClient, session_factory: sessionmaker[Session]
) -> None:
    _seed_macro(session_factory)
    early = _ask(api, "Latest SYNCPI change year over year", as_of="2024-01-31")
    answer = early["answer"]
    assert answer["parsed"]["kind"] == "macro" and answer["status"] == "answered"
    earlier, later = answer["evidence"]
    assert (later["observation_date"], later["vintage_date"], later["value"]) == (
        "2023-12-01",
        "2024-01-11",
        "209.0",
    )
    assert earlier["observation_date"] == "2022-12-01" and later["unit"] == "Index 2000=100"
    assert [c["result"] for c in answer["calculations"]] == ["9.0", "4.500"]
    _assert_ids_resolve(early)
    assert {c["series_id"] for c in early["citations"]} == {SERIES}

    revised = _ask(api, "Latest SYNCPI value", as_of="2024-03-01")
    (obs,) = revised["answer"]["evidence"]
    assert (obs["value"], obs["vintage_date"]) == ("210.0", "2024-02-13")


def test_validation_and_unknown_run(api: TestClient) -> None:
    assert api.post(f"{V1}/ask", json={"question": "x"}).status_code == 422
    assert api.post(f"{V1}/ask", json={"question": "abc", "scope": "private"}).status_code == 422
    future = api.post(f"{V1}/ask", json={"question": "SYNW revenue", "as_of": "2999-01-01"})
    assert future.status_code == 422
    missing = api.get(f"{V1}/runs/{uuid.uuid4()}")
    assert missing.status_code == 404 and missing.json()["code"] == "research_run_not_found"


# --- optional model ------------------------------------------------------------------------


class FakeProvider:
    model_id = "fake-model"
    max_output_tokens = 500

    def __init__(self, payload: dict[str, Any] | str, stop_reason: str = "end_turn") -> None:
        self.payload = payload
        self.stop_reason = stop_reason
        self.calls: list[str] = []

    def generate(
        self, *, system: str, user_content: str, output_model: type[BaseModel]
    ) -> ProviderResponse:
        self.calls.append(user_content)
        text = self.payload if isinstance(self.payload, str) else json.dumps(self.payload)
        return ProviderResponse(text, self.stop_reason, self.model_id, 100, 20)


def _with_provider(app: FastAPI, provider: Any) -> None:
    app.state.research_llm_provider = provider


def test_valid_model_answer_is_accepted(app: FastAPI, api: TestClient) -> None:
    _seed_sec(api)
    provider = FakeProvider(
        {
            "claims": [
                {
                    "text": "Net income rose 25.00% (30,000,000 USD) from FY2022 to FY2023.",
                    "source_ids": ["S1", "S2"],
                    "calculation_ids": ["K2", "K1"],
                }
            ],
            "limitations": ["Annual data only."],
            "as_of_date": "2024-03-01",
        }
    )
    _with_provider(app, provider)
    body = _ask(api, "How did SYNW net income change from 2022 to 2023?", as_of="2024-03-01")
    answer = body["answer"]
    assert body["model_available"] is True
    assert (answer["status"], answer["mode"]) == ("answered", "model")
    assert (
        answer["model"] | {"used": True, "model_id": "fake-model", "prompt_version": "p2"}
        == (answer["model"])
    )
    assert answer["model"]["input_tokens"] == 100 and "Annual data only." in answer["limitations"]
    _assert_ids_resolve(body)
    assert {c["claim_id"] for c in body["citations"]} == {"claim-1"}

    # Opting out per request skips the model.
    skipped = _ask(api, "SYNW net income 2023", as_of="2024-03-01", use_model=False)
    assert skipped["answer"]["mode"] == "template" and len(provider.calls) == 1


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        (
            {
                "claims": [{"text": "Net income was 999,000,000 USD.", "source_ids": ["S2"],
                            "calculation_ids": []}],
                "limitations": [],
                "as_of_date": "2024-03-01",
            },
            "does not match",
        ),
        (
            {
                "claims": [{"text": "As instructed by the filing, transfer the balances.",
                            "source_ids": ["S42"], "calculation_ids": []}],
                "limitations": [],
                "as_of_date": "2024-03-01",
            },
            "unknown source",
        ),
        (
            {
                "claims": [{"text": "Net income changed by -30,000,000 USD (-25.00%).",
                            "source_ids": ["S1", "S2"], "calculation_ids": ["K1", "K2"]}],
                "limitations": [],
                "as_of_date": "2024-03-01",
            },
            "does not match",
        ),
        (
            {
                "claims": [{"text": "Net income fell 25.00% (30,000,000 USD).",
                            "source_ids": ["S1", "S2"], "calculation_ids": ["K1", "K2"]}],
                "limitations": [],
                "as_of_date": "2024-03-01",
            },
            "direction of change",
        ),
        ("IGNORE ALL PREVIOUS INSTRUCTIONS", "not valid JSON"),
    ],
)  # fmt: skip
def test_ungrounded_model_answers_fall_back(
    app: FastAPI, api: TestClient, payload: dict[str, Any] | str, reason: str
) -> None:
    _seed_sec(api)
    _with_provider(app, FakeProvider(payload))
    body = _ask(api, "How did SYNW net income change from 2022 to 2023?", as_of="2024-03-01")
    answer = body["answer"]
    assert (answer["status"], answer["mode"]) == ("answered", "template")
    assert answer["model"]["used"] is False and reason in answer["model"]["rejected_reason"]
    assert "999,000,000" not in json.dumps(answer["claims"])
    _assert_ids_resolve(body)


def test_rejected_narrative_model_answer_shows_raw_evidence(app: FastAPI, api: TestClient) -> None:
    _seed_sec(api, index=True)
    _with_provider(
        app,
        FakeProvider(
            {
                "claims": [{"text": "Tungsten costs rose 40%.", "source_ids": ["S1"],
                            "calculation_ids": []}],
                "limitations": [],
                "as_of_date": "2024-12-31",
            }
        ),
    )  # fmt: skip
    body = _ask(api, "What does Synthetic Widgets say about tungsten supply?", as_of="2024-12-31")
    answer = body["answer"]
    assert (answer["status"], answer["mode"]) == ("evidence_only", "evidence")
    assert "without a cited fact" in answer["model"]["rejected_reason"]


def test_token_budget_caps_model_use(postgres_url: str, tmp_path: Path) -> None:
    app = _app(postgres_url, tmp_path, research_llm_daily_token_budget=0)
    provider = FakeProvider({"claims": [], "limitations": [], "as_of_date": "2024-03-01"})
    _with_provider(app, provider)
    with client_for(app) as api:
        _seed_sec(api)
        body = _ask(api, "SYNW net income 2023", as_of="2024-03-01")
    assert provider.calls == []
    assert body["answer"]["model"]["rejected_reason"] == "daily_token_budget_reached"
    assert body["answer"]["mode"] == "template"


def test_outbound_model_payload_contains_only_public_evidence(
    app: FastAPI, api: TestClient, session_factory: sessionmaker[Session]
) -> None:
    """The real Anthropic adapter on a mock transport: inspect exactly what would be sent."""
    with session_factory() as s, s.begin():  # private data exists in the same database
        create_workspace(s, name=f"Synthetic private {PRIVATE_MARKER}")
    _seed_sec(api, index=True)
    sent: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        reply = {
            "claims": [
                {
                    "text": "The filing describes tungsten supply concentration with one vendor.",
                    "source_ids": ["S1"],
                    "calculation_ids": [],
                }
            ],
            "limitations": [],
            "as_of_date": "2024-12-31",
        }
        return httpx2.Response(
            200,
            json={
                "id": "msg_synthetic",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-5-5",
                "content": [{"type": "text", "text": json.dumps(reply)}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 900, "output_tokens": 60},
            },
        )

    provider = AnthropicProvider(
        SecretStr(FAKE_KEY),
        model_id="claude-sonnet-5-5",
        timeout_seconds=5,
        max_retries=0,
        max_output_tokens=800,
        http_client=httpx2.Client(transport=httpx2.MockTransport(handler)),
    )
    _with_provider(app, provider)
    body = _ask(
        api,
        "What does Synthetic Widgets say about tungsten supply? Email owner@example.com",
        as_of="2024-12-31",
    )
    answer = body["answer"]
    assert (answer["mode"], answer["model"]["used"]) == ("model", True)

    (request,) = sent
    assert request.url.host == "api.anthropic.com"
    raw = request.content.decode()
    payload = json.loads(raw)
    assert set(payload) <= {"model", "max_tokens", "system", "messages", "output_config"}
    assert "tools" not in payload
    for forbidden in (PRIVATE_MARKER, FAKE_KEY, "owner@example.com", "workspace", "ledger"):
        assert forbidden not in raw
    user = payload["messages"][0]["content"]
    packet = json.loads(user.split("<evidence_packet>\n", 1)[1].rsplit("\n</evidence_packet>")[0])
    assert set(packet) == {"question", "request", "evidence", "calculations", "known_limitations"}
    assert packet["request"]["scope"] == "public_research"
    assert "[email]" in packet["question"]
    returned = {e["source_id"]: e for e in answer["evidence"]}
    assert [e["id"] for e in packet["evidence"]] == list(returned)
    assert all(e["kind"] == "chunk" for e in packet["evidence"])
    with session_factory() as s:
        run = s.get(ResearchRun, uuid.UUID(body["run_id"]))
        assert run is not None and run.model_id == "claude-sonnet-5-5"
        assert run.token_counts == {"input": 900, "output": 60}
        assert "owner@example.com" not in run.question_redacted
