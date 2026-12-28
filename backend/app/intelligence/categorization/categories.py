"""The category tree of a workspace: default seed, lookups and edits."""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.core.models import Workspace
from app.core.scoped import find_scoped, get_scoped
from app.intelligence.categorization.seed import category_paths
from app.ledger.common import audit
from app.ledger.enums import FlowGroup
from app.ledger.models import Category


def ensure_categories(session: Session, workspace_id: uuid.UUID) -> None:
    """Seed the default tree once per workspace (race-safe: locks the workspace row)."""
    has_any = session.scalar(
        select(Category.id).where(Category.workspace_id == workspace_id).limit(1)
    )
    if has_any is not None:
        return
    session.execute(select(Workspace.id).where(Workspace.id == workspace_id).with_for_update())
    if session.scalar(select(Category.id).where(Category.workspace_id == workspace_id).limit(1)):
        return
    roots: dict[str, uuid.UUID] = {}
    for name, group, parent in category_paths():
        category = Category(
            id=uuid.uuid4(),
            workspace_id=workspace_id,
            parent_id=roots[parent] if parent else None,
            name=name,
            flow_group=group,
            active=True,
        )
        session.add(category)
        if parent is None:
            roots[name] = category.id
    session.flush()


def load_categories(session: Session, workspace_id: uuid.UUID) -> list[Category]:
    ensure_categories(session, workspace_id)
    return list(
        session.scalars(
            select(Category)
            .where(Category.workspace_id == workspace_id)
            .order_by(Category.parent_id.is_not(None), Category.name)
        )
    )


def category_path(category: Category, by_id: dict[uuid.UUID, Category]) -> str:
    names = [category.name]
    seen = {category.id}
    parent = by_id.get(category.parent_id) if category.parent_id else None
    while parent is not None and parent.id not in seen:
        names.append(parent.name)
        seen.add(parent.id)
        parent = by_id.get(parent.parent_id) if parent.parent_id else None
    return " / ".join(reversed(names))


def _get_category(session: Session, workspace_id: uuid.UUID, category_id: uuid.UUID) -> Category:
    return get_scoped(
        session,
        Category,
        category_id,
        workspace_id,
        code="category_not_found",
        message="The category was not found.",
    )


def _active_category(
    session: Session, workspace_id: uuid.UUID, category_id: uuid.UUID, field: str
) -> Category:
    category = find_scoped(session, Category, category_id, workspace_id)
    if category is None:
        raise AppError(
            "unknown_category", "The category does not exist.", status_code=422, field=field
        )
    if not category.active:
        raise AppError(
            "inactive_category", "The category is inactive.", status_code=422, field=field
        )
    return category


def _clean_name(name: str) -> str:
    cleaned = " ".join(name.split())
    if not cleaned:
        raise AppError("blank_name", "The name must not be blank.", status_code=422, field="name")
    return cleaned


def create_category(
    session: Session,
    workspace_id: uuid.UUID,
    *,
    name: str,
    parent_id: uuid.UUID | None,
    flow_group: FlowGroup | None,
) -> Category:
    ensure_categories(session, workspace_id)
    parent = _active_category(session, workspace_id, parent_id, "parent_id") if parent_id else None
    group = flow_group or (FlowGroup(parent.flow_group) if parent else None)
    if group is None:
        raise AppError(
            "flow_group_required",
            "A root category needs a flow group.",
            status_code=422,
            field="flow_group",
        )
    cleaned = _clean_name(name)
    clash = session.scalar(
        select(Category.id).where(
            Category.workspace_id == workspace_id,
            Category.name == cleaned,
            Category.parent_id.is_(None) if parent is None else Category.parent_id == parent.id,
        )
    )
    if clash is not None:
        raise AppError(
            "category_exists", "A category with this name already exists.", status_code=409
        )
    category = Category(
        workspace_id=workspace_id,
        parent_id=parent.id if parent else None,
        name=cleaned,
        flow_group=group,
        active=True,
    )
    session.add(category)
    session.flush()
    audit(session, workspace_id, "category.created", "category", category.id, actor="owner")
    return category


def update_category(
    session: Session,
    workspace_id: uuid.UUID,
    category_id: uuid.UUID,
    *,
    name: str | None = None,
    active: bool | None = None,
) -> Category:
    category = _get_category(session, workspace_id, category_id)
    if name is not None:
        cleaned = _clean_name(name)
        clash = session.scalar(
            select(Category.id).where(
                Category.workspace_id == workspace_id,
                Category.name == cleaned,
                Category.id != category.id,
                Category.parent_id.is_(None)
                if category.parent_id is None
                else Category.parent_id == category.parent_id,
            )
        )
        if clash is not None:
            raise AppError(
                "category_exists", "A category with this name already exists.", status_code=409
            )
        category.name = cleaned
    if active is not None:
        category.active = active
    session.flush()
    audit(session, workspace_id, "category.updated", "category", category.id, actor="owner")
    return category
