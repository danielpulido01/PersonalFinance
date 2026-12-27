"""The authenticated owner's workspace (resolved server-side, never from client input)."""

from __future__ import annotations

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field

from app.api.auth import WorkspaceResponse
from app.auth.deps import CurrentWorkspace
from app.core.db import DbSession
from app.core.timezones import TimeZoneName
from app.core.workspaces import set_timezone

router = APIRouter(prefix="/workspace", tags=["workspace"])


class WorkspaceUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    timezone: TimeZoneName = Field(description='IANA time zone that decides "today".')


@router.get("", operation_id="getCurrentWorkspace")
def get_current_workspace_route(workspace: CurrentWorkspace) -> WorkspaceResponse:
    return WorkspaceResponse.of(workspace)


@router.patch("", operation_id="updateCurrentWorkspace")
def patch_current_workspace(
    body: WorkspaceUpdate, workspace: CurrentWorkspace, db: DbSession
) -> WorkspaceResponse:
    """Change the workspace time zone. Stored dates and times stay as they are."""
    with db.begin():
        return WorkspaceResponse.of(set_timezone(db, workspace.id, body.timezone, actor="owner"))
