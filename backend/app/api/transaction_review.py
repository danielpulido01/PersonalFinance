"""``/api/v1/transactions/review``: categorized transaction list, accept/override, lineage (WI-09).

Lists booked cash source events with their current category, the deterministic suggestion and
its reason, the transfer status (separate from category) and lineage ids. Confirming a category
books it through a correction (posted entries are immutable) and records ``category_feedback``.
"""

from __future__ import annotations

import base64
import binascii
import json
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import DBAPIError

from app.auth.deps import CurrentWorkspace
from app.core.db import DbSession
from app.core.errors import AppError, ErrorResponse
from app.core.money import MoneyStr
from app.intelligence.categorization import service
from app.intelligence.categorization.schemas import CategorySuggestionRead

router = APIRouter(prefix="/transactions/review", tags=["transactions"])

DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 200

_ERRORS: dict[int | str, dict[str, Any]] = {
    404: {"model": ErrorResponse, "description": "Not found"},
    409: {"model": ErrorResponse, "description": "Conflict"},
}


class ReviewLineage(BaseModel):
    import_batch_id: uuid.UUID | None
    staged_row_id: uuid.UUID | None
    row_number: int | None
    source_namespace: str


class ReviewItemRead(BaseModel):
    event_id: uuid.UUID
    booked_date: date
    account_id: uuid.UUID
    account_label: str
    account_subtype: str
    description: str | None
    amount: MoneyStr | None = Field(description="Signed: positive = money into the account.")
    currency: str | None
    entry_id: uuid.UUID | None = Field(
        description="Active journal entry; send it back as `expected_entry_id` when categorizing."
    )
    category_id: uuid.UUID | None
    category_path: str | None
    flow_group: str | None
    review_status: service.ReviewStatus
    feedback_method: str | None = Field(
        description="Latest confirmation: manual, rule_accepted or keyword_accepted."
    )
    suggestion: CategorySuggestionRead | None
    transfer_status: str | None = Field(
        description="Transfer matching status (proposed/confirmed), independent of category."
    )
    lineage: ReviewLineage

    @classmethod
    def of(cls, item: service.ReviewItem) -> ReviewItemRead:
        e = item.event
        p = e.canonical_payload

        def uid(value: Any) -> uuid.UUID | None:
            try:
                return uuid.UUID(str(value)) if value else None
            except ValueError:
                return None

        amount = item.amount
        return cls(
            event_id=e.id,
            booked_date=e.booked_date,
            account_id=e.account_id,
            account_label=item.account_label,
            account_subtype=item.account_subtype,
            description=item.description,
            amount=amount if isinstance(amount, Decimal) else None,
            currency=p.get("currency"),
            entry_id=item.entry_id,
            category_id=item.category_id,
            category_path=item.category_path,
            flow_group=item.flow_group,
            review_status=item.review_status,
            feedback_method=item.feedback_method,
            suggestion=CategorySuggestionRead.of(item.suggestion, item.suggestion_path),
            transfer_status=item.transfer_status,
            lineage=ReviewLineage(
                import_batch_id=e.import_batch_id,
                staged_row_id=uid(p.get("staged_row_id")),
                row_number=p.get("row_number") if isinstance(p.get("row_number"), int) else None,
                source_namespace=e.source_namespace,
            ),
        )


class ReviewPage(BaseModel):
    items: list[ReviewItemRead]
    next_cursor: str | None = Field(description="Opaque; pass as `cursor` for the next page.")


def _encode_cursor(d: date, event_id: uuid.UUID) -> str:
    raw = json.dumps({"d": d.isoformat(), "id": str(event_id)}).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[date, uuid.UUID]:
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        return date.fromisoformat(data["d"]), uuid.UUID(data["id"])
    except (binascii.Error, ValueError, KeyError, TypeError):
        raise AppError(
            "invalid_cursor", "The pagination cursor is invalid.", status_code=422, field="cursor"
        ) from None


def _filters(
    start_date: date | None,
    end_date: date | None,
    account_id: uuid.UUID | None,
    category_id: uuid.UUID | None,
    uncategorized: bool,
) -> service.ReviewFilters:
    if start_date and end_date and start_date > end_date:
        raise AppError(
            "invalid_date_range", "start_date must not be after end_date.", status_code=422
        )
    if category_id and uncategorized:
        raise AppError(
            "conflicting_filters",
            "Use either category_id or uncategorized, not both.",
            status_code=422,
            field="uncategorized",
        )
    return service.ReviewFilters(
        start_date=start_date,
        end_date=end_date,
        account_id=account_id,
        category_id=category_id,
        uncategorized=uncategorized,
    )


@router.get("", operation_id="listTransactionReview")
def list_review(
    workspace: CurrentWorkspace,
    db: DbSession,
    start_date: date | None = None,
    end_date: date | None = None,
    account_id: uuid.UUID | None = None,
    category_id: Annotated[
        uuid.UUID | None, Query(description="Includes the category's subcategories.")
    ] = None,
    uncategorized: Annotated[
        bool, Query(description="Only booked events without a category.")
    ] = False,
    cursor: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
) -> ReviewPage:
    """Transactions newest first with category, suggestion + reason and lineage ids."""
    filters = _filters(start_date, end_date, account_id, category_id, uncategorized)
    after = _decode_cursor(cursor) if cursor else None
    with db.begin():
        items, more = service.review_items(db, workspace.id, filters, after=after, limit=limit)
        out = [ReviewItemRead.of(i) for i in items]
    last = items[-1].event if items else None
    return ReviewPage(
        items=out,
        next_cursor=_encode_cursor(last.booked_date, last.id) if more and last else None,
    )


class CategorizeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category_id: uuid.UUID
    expected_entry_id: uuid.UUID | None = Field(
        default=None, description="The `entry_id` the reviewer saw (409 if it changed)."
    )


class CategorizeRead(BaseModel):
    event_id: uuid.UUID
    entry_id: uuid.UUID = Field(description="The active entry after categorizing.")
    previous_entry_id: uuid.UUID
    category_id: uuid.UUID
    method: str = Field(description="manual (override) or rule_accepted/keyword_accepted.")
    changed: bool = Field(description="False when the entry already had this category.")

    @classmethod
    def of(cls, r: service.CategorizeResult) -> CategorizeRead:
        return cls(
            event_id=r.event_id,
            entry_id=r.entry_id,
            previous_entry_id=r.previous_entry_id,
            category_id=r.category_id,
            method=r.method,
            changed=r.changed,
        )


def _ledger_violation() -> AppError:
    return AppError(
        "ledger_invariant_violation",
        "The database rejected the entry because it breaks a ledger rule.",
        status_code=422,
    )


@router.post("/{event_id}/category", operation_id="categorizeTransaction", responses=_ERRORS)
def categorize(
    event_id: uuid.UUID, body: CategorizeIn, workspace: CurrentWorkspace, db: DbSession
) -> CategorizeRead:
    """Accept the suggestion or override it. Choosing a category other than the suggestion is
    recorded as a manual label that rules never overwrite."""
    try:
        with db.begin():
            result = service.categorize_event(
                db,
                workspace.id,
                event_id,
                body.category_id,
                expected_entry_id=body.expected_entry_id,
            )
            assert result is not None  # noqa: S101 - only bulk mode returns None
            out = CategorizeRead.of(result)
    except DBAPIError:
        raise _ledger_violation() from None
    return out


class ApplySuggestionsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_ids: list[uuid.UUID] | None = Field(
        default=None, max_length=500, description="Limit to these events (default: all)."
    )
    start_date: date | None = None
    end_date: date | None = None
    account_id: uuid.UUID | None = None


class ApplySuggestionsRead(BaseModel):
    applied: list[CategorizeRead]
    skipped: int = Field(description="Events without a suggestion or with a manual label.")


@router.post("/apply-suggestions", operation_id="applyCategorySuggestions", responses=_ERRORS)
def apply_suggestions(
    body: ApplySuggestionsIn, workspace: CurrentWorkspace, db: DbSession
) -> ApplySuggestionsRead:
    """Confirm current suggestions for *uncategorized* events only (max 500 per call).
    Categorized and manually labelled events are never changed by rules."""
    filters = _filters(body.start_date, body.end_date, body.account_id, None, True)
    if body.event_ids is not None:
        filters = service.ReviewFilters(
            start_date=filters.start_date,
            end_date=filters.end_date,
            account_id=filters.account_id,
            uncategorized=True,
            event_ids=tuple(body.event_ids),
        )
    try:
        with db.begin():
            result = service.apply_suggestions(db, workspace.id, filters)
            out = ApplySuggestionsRead(
                applied=[CategorizeRead.of(r) for r in result.applied], skipped=result.skipped
            )
    except DBAPIError:
        raise _ledger_violation() from None
    return out


class LineageEntryRead(BaseModel):
    entry_id: uuid.UUID
    type: str
    status: str
    effective_date: date
    reversal_of: uuid.UUID | None
    active: bool = Field(description="True for the entry currently booking this event.")
    posted_at: datetime | None


class FeedbackRead(BaseModel):
    id: uuid.UUID
    proposed_category: uuid.UUID | None
    user_category: uuid.UUID | None
    method: str
    model_version: str | None
    reviewed_at: datetime | None


class LineageRead(BaseModel):
    event_id: uuid.UUID
    source_namespace: str
    external_id: str | None
    occurrence: int
    booked_date: date
    account_id: uuid.UUID
    account_label: str
    import_batch_id: uuid.UUID | None
    import_status: str | None
    import_created_at: datetime | None
    source_type: str | None
    source_imported_at: datetime | None
    staged_row_id: uuid.UUID | None
    row_number: int | None
    staged_row_status: str | None
    entries: list[LineageEntryRead]
    feedback: list[FeedbackRead]


@router.get("/{event_id}/lineage", operation_id="getTransactionLineage", responses=_ERRORS)
def get_lineage(event_id: uuid.UUID, workspace: CurrentWorkspace, db: DbSession) -> LineageRead:
    """Source lineage: import batch, staged row, journal entries (incl. corrections), feedback.
    No raw file content, file names or account numbers are returned."""
    with db.begin():
        lin = service.lineage(db, workspace.id, event_id)
        e, b, f, r = lin.event, lin.batch, lin.source_file, lin.staged_row
        return LineageRead(
            event_id=e.id,
            source_namespace=e.source_namespace,
            external_id=e.external_id,
            occurrence=e.occurrence,
            booked_date=e.booked_date,
            account_id=lin.account.id,
            account_label=lin.account.label,
            import_batch_id=b.id if b else None,
            import_status=str(b.status) if b else None,
            import_created_at=b.created_at if b else None,
            source_type=f.source_type if f else None,
            source_imported_at=f.imported_at if f else None,
            staged_row_id=r.id if r else None,
            row_number=r.row_number if r else None,
            staged_row_status=str(r.status) if r else None,
            entries=[
                LineageEntryRead(
                    entry_id=le.entry.id,
                    type=le.entry.type,
                    status=str(le.entry.status),
                    effective_date=le.entry.effective_date,
                    reversal_of=le.entry.reversal_of,
                    active=le.active,
                    posted_at=le.entry.posted_at,
                )
                for le in lin.entries
            ],
            feedback=[
                FeedbackRead(
                    id=fb.id,
                    proposed_category=fb.proposed_category,
                    user_category=fb.user_category,
                    method=fb.method,
                    model_version=fb.model_version,
                    reviewed_at=fb.reviewed_at,
                )
                for fb in lin.feedback
            ],
        )
