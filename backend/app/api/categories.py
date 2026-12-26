"""``/api/v1/categories`` and ``/api/v1/category-rules`` (WI-09).

Categories form a tree with a flow group (income, consumption, fee, transfer...). The default
tree is seeded on first use. Rules are deterministic, versioned and editable; they match
normalized description words (never IDs or card numbers), optionally an account subtype and a
money direction. Updates and deactivation are optimistic on the rule ``version``.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.auth.deps import CurrentWorkspace
from app.core.db import DbSession
from app.core.errors import ErrorResponse
from app.intelligence.categorization import service
from app.intelligence.models import CategoryRule
from app.ledger.enums import FlowGroup
from app.ledger.models import Category

categories_router = APIRouter(prefix="/categories", tags=["categories"])
rules_router = APIRouter(prefix="/category-rules", tags=["categories"])

_ERRORS: dict[int | str, dict[str, Any]] = {
    404: {"model": ErrorResponse, "description": "Not found"},
    409: {"model": ErrorResponse, "description": "Conflict"},
}

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Keyword = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]


class CategoryRead(BaseModel):
    id: uuid.UUID
    parent_id: uuid.UUID | None
    name: str
    path: str = Field(description='Full path, e.g. "Living / Groceries".')
    flow_group: str
    active: bool


def _category_reads(categories: list[Category]) -> list[CategoryRead]:
    by_id = {c.id: c for c in categories}
    out = [
        CategoryRead(
            id=c.id,
            parent_id=c.parent_id,
            name=c.name,
            path=service.category_path(c, by_id),
            flow_group=c.flow_group,
            active=c.active,
        )
        for c in categories
    ]
    return sorted(out, key=lambda c: c.path)


class CategoryCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Name
    parent_id: uuid.UUID | None = None
    flow_group: FlowGroup | None = Field(
        default=None, description="Required for a root; children inherit the parent's group."
    )


class CategoryUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Name | None = None
    active: bool | None = None


@categories_router.get("", operation_id="listCategories")
def list_categories(
    workspace: CurrentWorkspace,
    db: DbSession,
    include_inactive: Annotated[bool, Query()] = False,
) -> list[CategoryRead]:
    """The category tree (flat, sorted by path); the default tree is seeded on first use."""
    with db.begin():
        reads = _category_reads(service.load_categories(db, workspace.id))
    return [c for c in reads if include_inactive or c.active]


@categories_router.post(
    "", operation_id="createCategory", status_code=status.HTTP_201_CREATED, responses=_ERRORS
)
def create_category(
    body: CategoryCreate, workspace: CurrentWorkspace, db: DbSession
) -> CategoryRead:
    with db.begin():
        created = service.create_category(
            db, workspace.id, name=body.name, parent_id=body.parent_id, flow_group=body.flow_group
        )
        reads = _category_reads(service.load_categories(db, workspace.id))
    return next(c for c in reads if c.id == created.id)


@categories_router.patch("/{category_id}", operation_id="updateCategory", responses=_ERRORS)
def update_category(
    category_id: uuid.UUID, body: CategoryUpdate, workspace: CurrentWorkspace, db: DbSession
) -> CategoryRead:
    """Rename or (de)activate. Categories are never deleted: past postings reference them."""
    with db.begin():
        service.update_category(db, workspace.id, category_id, name=body.name, active=body.active)
        reads = _category_reads(service.load_categories(db, workspace.id))
    return next(c for c in reads if c.id == category_id)


# --------------------------------------------------------------------------- rules


class RuleBody(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "name": "Synthetic grocer",
                    "category_id": "00000000-0000-0000-0000-000000000000",
                    "keywords": ["fresh market"],
                    "priority": 10,
                    "account_subtype": "credit_card",
                    "direction": "outflow",
                }
            ]
        },
    )

    name: Name
    category_id: uuid.UUID
    keywords: list[Keyword] = Field(
        min_length=1,
        max_length=20,
        description="Words/phrases matched against the normalized description (no digits).",
    )
    priority: int = Field(default=100, ge=0, le=100000, description="Lower runs first.")
    match_mode: Literal["any", "all"] = "any"
    account_subtype: Annotated[str, StringConstraints(max_length=32)] | None = None
    direction: Literal["inflow", "outflow"] | None = None
    active: bool = True

    def to_input(self) -> service.RuleInput:
        return service.RuleInput(
            name=self.name,
            category_id=self.category_id,
            keywords=self.keywords,
            priority=self.priority,
            match_mode=self.match_mode,
            account_subtype=self.account_subtype,
            direction=self.direction,
            active=self.active,
        )


class RuleUpdate(RuleBody):
    version: int = Field(ge=1, description="The version being edited (optimistic concurrency).")


class RuleRead(BaseModel):
    id: uuid.UUID
    name: str
    category_id: uuid.UUID
    keywords: list[str]
    priority: int
    match_mode: str
    account_subtype: str | None
    direction: str | None
    active: bool
    version: int
    created_at: datetime
    updated_at: datetime

    @classmethod
    def of(cls, r: CategoryRule) -> RuleRead:
        return cls(
            id=r.id,
            name=r.name,
            category_id=r.category_id,
            keywords=[str(k) for k in r.keywords],
            priority=r.priority,
            match_mode=r.match_mode,
            account_subtype=r.account_subtype,
            direction=r.direction,
            active=r.active,
            version=r.version,
            created_at=r.created_at,
            updated_at=r.updated_at,
        )


@rules_router.get("", operation_id="listCategoryRules")
def list_rules(workspace: CurrentWorkspace, db: DbSession) -> list[RuleRead]:
    """All rules in evaluation order (priority, then name)."""
    with db.begin():
        return [RuleRead.of(r) for r in service.list_rules(db, workspace.id)]


@rules_router.post(
    "", operation_id="createCategoryRule", status_code=status.HTTP_201_CREATED, responses=_ERRORS
)
def create_rule(body: RuleBody, workspace: CurrentWorkspace, db: DbSession) -> RuleRead:
    with db.begin():
        return RuleRead.of(service.create_rule(db, workspace.id, body.to_input()))


@rules_router.get("/{rule_id}", operation_id="getCategoryRule", responses=_ERRORS)
def get_rule(rule_id: uuid.UUID, workspace: CurrentWorkspace, db: DbSession) -> RuleRead:
    with db.begin():
        return RuleRead.of(service.get_rule(db, workspace.id, rule_id))


@rules_router.put("/{rule_id}", operation_id="updateCategoryRule", responses=_ERRORS)
def update_rule(
    rule_id: uuid.UUID, body: RuleUpdate, workspace: CurrentWorkspace, db: DbSession
) -> RuleRead:
    """Replace the rule definition; the version increases (409 if ``version`` is stale)."""
    with db.begin():
        rule = service.update_rule(
            db, workspace.id, rule_id, body.to_input(), expected_version=body.version
        )
        return RuleRead.of(rule)


@rules_router.delete("/{rule_id}", operation_id="deactivateCategoryRule", responses=_ERRORS)
def deactivate_rule(
    rule_id: uuid.UUID,
    workspace: CurrentWorkspace,
    db: DbSession,
    version: Annotated[int, Query(ge=1, description="The version being deactivated.")],
) -> RuleRead:
    """Deactivate (soft delete) a rule; suggestions stop using it immediately."""
    with db.begin():
        return RuleRead.of(
            service.deactivate_rule(db, workspace.id, rule_id, expected_version=version)
        )
