"""``/api/v1/research``: grounded, public-only research answers (WI-22).

``POST /research/ask`` parses the question deterministically, retrieves public facts,
observations or filing passages, calculates deterministically and returns structured claims
whose source/calculation IDs all resolve to the returned evidence - or an explicit abstention.
An optional model is used only when explicitly enabled with an API key; it receives public
evidence only. ``GET /research/runs/{id}`` returns a stored run with its citations.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Path, Request, status
from pydantic import BaseModel, ConfigDict, Field

from app.api.research_deps import parse_cik
from app.core.config import Settings
from app.core.db import DbSession
from app.core.deps import AppSettings, SessionFactory
from app.core.errors import AppError, ErrorResponse
from app.core.redaction import settings_secrets
from app.research.assistant.evidence import utc_today
from app.research.assistant.parser import MAX_QUESTION_LENGTH
from app.research.assistant.provider import LLMProvider, build_provider, llm_configured
from app.research.assistant.schemas import CitationRead, ResearchAnswer
from app.research.assistant.service import AskInput, Budget, StoredRun, ask, get_run

router = APIRouter(prefix="/research", tags=["research"])

_ERRORS: dict[int | str, dict[str, Any]] = {
    404: {"model": ErrorResponse, "description": "Research run not found"},
}


def get_research_provider(request: Request) -> LLMProvider | None:
    """The configured model provider, or ``None`` (default: no key or no explicit opt-in)."""
    override: LLMProvider | None = getattr(request.app.state, "research_llm_provider", None)
    if override is not None:
        return override
    settings: Settings = request.app.state.settings
    return build_provider(settings)


class AskRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {"question": "What was Synthetic Widgets revenue in 2023?", "as_of": "2024-12-31"}
            ]
        },
    )

    question: str = Field(min_length=3, max_length=MAX_QUESTION_LENGTH)
    cik: str | None = Field(
        default=None, min_length=1, max_length=13, description="Optional issuer override"
    )
    as_of: date | None = Field(default=None, description="Point-in-time date (default: today, UTC)")
    scope: Literal["public_research"] = "public_research"
    use_model: bool = Field(
        default=True, description="Use the optional model if it is configured and enabled"
    )


class ResearchRunResponse(BaseModel):
    run_id: uuid.UUID
    created_at: datetime
    latency_ms: int | None
    model_available: bool
    answer: ResearchAnswer
    citations: list[CitationRead]


def _response(stored: StoredRun, model_available: bool) -> ResearchRunResponse:
    return ResearchRunResponse(
        run_id=stored.run_id,
        created_at=stored.created_at,
        latency_ms=stored.latency_ms,
        model_available=model_available,
        answer=stored.answer,
        citations=stored.citations,
    )


@router.post(
    "/ask",
    operation_id="askResearchQuestion",
    status_code=status.HTTP_201_CREATED,
    responses=_ERRORS,
)
def post_ask(
    body: AskRequest,
    settings: AppSettings,
    factory: SessionFactory,
    provider: Annotated[LLMProvider | None, Depends(get_research_provider)],
) -> ResearchRunResponse:
    """Answer a public research question with cited claims, or abstain."""
    question = body.question.strip()
    if len(question) < 3:
        raise AppError(
            "validation_error", "The question is too short.", status_code=422, field="question"
        )
    as_of = body.as_of or utc_today()
    if as_of > utc_today():
        raise AppError(
            "validation_error", "as_of cannot be in the future.", status_code=422, field="as_of"
        )
    stored = ask(
        factory,
        AskInput(
            question=question,
            as_of=as_of,
            cik=parse_cik(body.cik) if body.cik else None,
            use_model=body.use_model,
        ),
        provider=provider,
        budget=Budget(
            max_input_tokens=settings.research_llm_max_input_tokens,
            daily_token_budget=settings.research_llm_daily_token_budget,
        ),
        secrets=settings_secrets(settings),
    )
    return _response(stored, provider is not None)


@router.get("/runs/{run_id}", operation_id="getResearchRun", responses=_ERRORS)
def get_research_run(
    run_id: Annotated[uuid.UUID, Path()], request: Request, session: DbSession
) -> ResearchRunResponse:
    """A stored public-only research run with its structured answer and citations."""
    with session.begin():
        stored = get_run(session, run_id)
    if stored is None:
        raise AppError("research_run_not_found", "The research run was not found.", status_code=404)
    settings: Settings = request.app.state.settings
    has_override = getattr(request.app.state, "research_llm_provider", None) is not None
    return _response(stored, has_override or llm_configured(settings))
