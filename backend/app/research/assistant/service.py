"""Orchestrates a grounded research answer and persists the public-only run + citations.

Order: parse (deterministic) -> retrieve evidence and calculate (deterministic) -> build the
deterministic answer -> optionally ask the model (outside any DB transaction, within the token
budget) and accept its output only if every claim is grounded -> persist.

Outcomes:

* ``answered`` / ``model``: validated model claims.
* ``answered`` / ``template``: deterministic claims from facts/observations/calculations.
* ``evidence_only`` / ``evidence``: raw cited passages (narrative question without a usable
  model answer).
* ``abstained`` / ``abstention``: private or unsupported question, or no evidence.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from datetime import time as dtime

from sqlalchemy import Integer, cast, func, select
from sqlalchemy.orm import Session, sessionmaker

from app.research.assistant.evidence import (
    RETRIEVAL_VERSION,
    EvidencePacket,
    gather_evidence,
    load_issuer_refs,
    load_series_ids,
)
from app.research.assistant.parser import parse_question
from app.research.assistant.prompt import (
    PROMPT_VERSION,
    SYSTEM_PROMPT,
    build_user_content,
    estimate_tokens,
)
from app.research.assistant.provider import LLMProvider, ProviderError
from app.research.assistant.redact import PRIVATE_PLACEHOLDER, redact_question
from app.research.assistant.schemas import (
    MODEL_OUTPUT_SCHEMA,
    CitationRead,
    ModelInfo,
    ParsedQuestion,
    ResearchAnswer,
)
from app.research.assistant.template import template_claims
from app.research.assistant.validate import GroundingError, check_claims, parse_model_answer
from app.research.models import Citation, ResearchRun

EVIDENCE_CLAIM_ID = "evidence"


@dataclass(frozen=True)
class AskInput:
    question: str
    as_of: date
    cik: str | None = None
    use_model: bool = True


@dataclass(frozen=True)
class Budget:
    max_input_tokens: int
    daily_token_budget: int


@dataclass(frozen=True)
class StoredRun:
    run_id: uuid.UUID
    created_at: datetime
    latency_ms: int | None
    answer: ResearchAnswer
    citations: list[CitationRead]


def tokens_used_today(session: Session, now: datetime) -> int:
    """Tokens recorded today (UTC). The budget check that uses it is read-then-call, not
    atomic: concurrent requests may overshoot the daily cap by at most one call each. That is
    acceptable for a single-user local app."""
    start = datetime.combine(now.astimezone(UTC).date(), dtime.min, tzinfo=UTC)
    used = session.execute(
        select(
            func.coalesce(
                func.sum(
                    func.coalesce(cast(ResearchRun.token_counts["input"].astext, Integer), 0)
                    + func.coalesce(cast(ResearchRun.token_counts["output"].astext, Integer), 0)
                ),
                0,
            )
        ).where(ResearchRun.created_at >= start)
    ).scalar_one()
    return int(used)


def _abstain(
    question: str, parsed: ParsedQuestion, reason: str, limits: list[str]
) -> ResearchAnswer:
    return ResearchAnswer(
        status="abstained",
        mode="abstention",
        as_of_date=parsed.as_of,
        question=question,
        parsed=parsed,
        claims=[],
        evidence=[],
        calculations=[],
        limitations=limits,
        abstention_reason=reason,
        retrieval_version=RETRIEVAL_VERSION,
        model=ModelInfo(used=False),
    )


def _deterministic(question: str, packet: EvidencePacket, model: ModelInfo) -> ResearchAnswer:
    claims = template_claims(packet)
    check_claims(claims, packet)  # templates obey the same grounding rules as the model
    if claims:
        status, mode = "answered", "template"
    else:
        status, mode = "evidence_only", "evidence"
    return ResearchAnswer(
        status=status,  # type: ignore[arg-type]
        mode=mode,  # type: ignore[arg-type]
        as_of_date=packet.parsed.as_of,
        question=question,
        parsed=packet.parsed,
        claims=claims,
        evidence=packet.evidence,
        calculations=packet.calculations,
        limitations=list(packet.limitations),
        retrieval_version=RETRIEVAL_VERSION,
        model=model,
    )


def _with_model(
    question: str,
    packet: EvidencePacket,
    provider: LLMProvider,
    budget: Budget,
    used_today: int,
) -> ResearchAnswer:
    user_content = build_user_content(question, packet)
    estimate = estimate_tokens(SYSTEM_PROMPT, user_content)
    info = ModelInfo(used=False, model_id=provider.model_id, prompt_version=PROMPT_VERSION)
    if estimate > budget.max_input_tokens:
        info.rejected_reason = "input_budget_exceeded"
        return _fallback(
            question,
            packet,
            info,
            "The evidence exceeds the model input budget; the model was not called.",
        )
    if used_today + estimate + provider.max_output_tokens > budget.daily_token_budget:
        info.rejected_reason = "daily_token_budget_reached"
        return _fallback(
            question,
            packet,
            info,
            "The daily model token budget is reached; the model was not called.",
        )
    try:
        response = provider.generate(
            system=SYSTEM_PROMPT, user_content=user_content, schema=MODEL_OUTPUT_SCHEMA
        )
    except ProviderError as exc:
        info.rejected_reason = exc.code
        return _fallback(
            question,
            packet,
            info,
            f"The model was unavailable ({exc.code}); showing the deterministic answer.",
        )
    info.model_id = response.model_id
    info.input_tokens = response.input_tokens
    info.output_tokens = response.output_tokens
    try:
        if response.stop_reason != "end_turn" or response.text is None:
            raise GroundingError(f"model stopped with {response.stop_reason}")
        claims, model_limits = parse_model_answer(response.text, packet)
    except GroundingError as exc:
        info.rejected_reason = exc.reason
        return _fallback(
            question,
            packet,
            info,
            "The model answer was rejected "
            "by grounding checks; showing deterministic/cited evidence instead.",
        )
    info.used = True
    limits = list(packet.limitations)
    limits += [m for m in model_limits if m not in limits]
    return ResearchAnswer(
        status="answered",
        mode="model",
        as_of_date=packet.parsed.as_of,
        question=question,
        parsed=packet.parsed,
        claims=claims,
        evidence=packet.evidence,
        calculations=packet.calculations,
        limitations=limits,
        retrieval_version=RETRIEVAL_VERSION,
        model=info,
    )


def _fallback(
    question: str, packet: EvidencePacket, info: ModelInfo, limitation: str
) -> ResearchAnswer:
    answer = _deterministic(question, packet, info)
    answer.limitations.append(limitation)
    return answer


def _citations(run_id: uuid.UUID, answer: ResearchAnswer, today: date) -> list[Citation]:
    by_id = {e.source_id: e for e in answer.evidence}
    pairs: list[tuple[str, str]] = [
        (claim.claim_id, sid) for claim in answer.claims for sid in claim.source_ids
    ]
    if answer.mode == "evidence":
        pairs = [(EVIDENCE_CLAIM_ID, e.source_id) for e in answer.evidence]
    rows: list[Citation] = []
    for claim_id, sid in pairs:
        ev = by_id[sid]
        rows.append(
            Citation(
                run_id=run_id,
                claim_id=claim_id,
                source_kind=ev.kind,
                filing_revision_id=ev.filing_revision_id,
                chunk_id=ev.chunk_id,
                fact_id=ev.fact_id,
                series_id=ev.series_id,
                observation_date=ev.observation_date,
                source_url=ev.source_url,
                quoted_span=ev.quote,
                span_start=ev.quote_start,
                span_end=ev.quote_end,
                retrieval_date=ev.retrieved_at.date() if ev.retrieved_at else today,
            )
        )
    return rows


def ask(
    factory: sessionmaker[Session],
    request: AskInput,
    *,
    provider: LLMProvider | None,
    budget: Budget,
    secrets: Iterable[str] = (),
) -> StoredRun:
    started = time.monotonic()
    now = datetime.now(UTC)
    # Parse the redacted text, so nothing masked can leak into the stored parse or the model.
    redacted = redact_question(request.question, secrets)
    with factory() as session, session.begin():
        parsed = parse_question(
            redacted,
            issuers=load_issuer_refs(session),
            as_of=request.as_of,
            known_series=load_series_ids(session),
            explicit_cik=request.cik,
        )
        packet = gather_evidence(session, parsed)
        used_today = tokens_used_today(session, now) if provider is not None else 0

    if parsed.kind == "private":
        question = PRIVATE_PLACEHOLDER
        answer = _abstain(question, parsed, parsed.reason or "private", [
            "Research answers use public SEC/FRED data only; private data is never read or sent.",
        ])  # fmt: skip
    else:
        question = redacted
        if parsed.kind == "unsupported":
            answer = _abstain(question, parsed, parsed.reason or "unsupported", [])
        elif not packet.evidence:
            answer = _abstain(
                question,
                parsed,
                "No public evidence was found for this question as of the requested date.",
                packet.limitations,
            )
        elif provider is not None and request.use_model:
            answer = _with_model(question, packet, provider, budget, used_today)
        else:
            answer = _deterministic(question, packet, ModelInfo(used=False))
            answer.limitations.append(
                "No model is configured or requested: this answer is built deterministically "
                "from the cited sources."
            )

    latency_ms = int((time.monotonic() - started) * 1000)
    with factory() as session, session.begin():
        run = ResearchRun(
            question_redacted=question,
            model_id=answer.model.model_id,
            retrieval_version=RETRIEVAL_VERSION,
            prompt_version=answer.model.prompt_version,
            as_of_date=answer.as_of_date,
            status=answer.status,
            output=answer.model_dump(mode="json"),
            latency_ms=latency_ms,
            token_counts={
                "input": answer.model.input_tokens or 0,
                "output": answer.model.output_tokens or 0,
            },
        )
        session.add(run)
        session.flush()
        citations = _citations(run.id, answer, now.date())
        session.add_all(citations)
        session.flush()
        stored = StoredRun(
            run.id, run.created_at, latency_ms, answer, [_citation_read(c) for c in citations]
        )
    return stored


def get_run(session: Session, run_id: uuid.UUID) -> StoredRun | None:
    run = session.get(ResearchRun, run_id)
    if run is None:
        return None
    citations = session.scalars(
        select(Citation).where(Citation.run_id == run_id).order_by(Citation.claim_id, Citation.id)
    )
    return StoredRun(
        run.id,
        run.created_at,
        run.latency_ms,
        ResearchAnswer.model_validate(run.output),
        [_citation_read(c) for c in citations],
    )


def _citation_read(c: Citation) -> CitationRead:
    return CitationRead(
        citation_id=c.id,
        claim_id=c.claim_id,
        source_kind=c.source_kind,
        filing_revision_id=c.filing_revision_id,
        chunk_id=c.chunk_id,
        fact_id=c.fact_id,
        series_id=c.series_id,
        observation_date=c.observation_date,
        source_url=c.source_url,
        quoted_span=c.quoted_span,
        span_start=c.span_start,
        span_end=c.span_end,
        retrieval_date=c.retrieval_date,
    )
