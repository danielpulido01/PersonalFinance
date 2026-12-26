"""The authenticated owner's workspace (resolved server-side, never from client input)."""

from __future__ import annotations

from fastapi import APIRouter

from app.api.auth import WorkspaceResponse
from app.auth.deps import CurrentWorkspace

router = APIRouter(prefix="/workspace", tags=["workspace"])


@router.get("", operation_id="getCurrentWorkspace")
def get_current_workspace_route(workspace: CurrentWorkspace) -> WorkspaceResponse:
    return WorkspaceResponse.of(workspace)
