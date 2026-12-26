"""``/api/v1/import-profiles``: create and read immutable, versioned import profiles.

``POST`` never edits: it stores the next version of the named profile. There is deliberately
no PUT/PATCH/DELETE.

TODO(WI-03): derive the workspace from the authenticated session instead of the
``X-Workspace-ID`` header.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Header, Query, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.core.db import DbSession
from app.core.errors import AppError, ErrorResponse
from app.ingestion.examples import USD_CARD
from app.ingestion.models import ImportProfile
from app.ingestion.profile_service import (
    WorkspaceNotFoundError,
    create_profile_version,
    get_profile,
    list_profiles,
    parse_configuration,
)
from app.ingestion.profiles import ProfileConfiguration, ProfileFormat

router = APIRouter(prefix="/import-profiles", tags=["import-profiles"])

WorkspaceId = Annotated[uuid.UUID, Header(alias="X-Workspace-ID")]
ProfileName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]

_NOT_FOUND: dict[int | str, dict[str, Any]] = {
    404: {"model": ErrorResponse, "description": "Workspace or profile not found"}
}


class ImportProfileCreate(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "name": "Synthetic USD credit card (CSV)",
                    "configuration": USD_CARD.model_dump(mode="json"),
                }
            ]
        },
    )

    name: ProfileName
    configuration: ProfileConfiguration


class ImportProfileRead(BaseModel):
    id: uuid.UUID
    name: str
    version: int = Field(ge=1)
    format: ProfileFormat
    configuration: ProfileConfiguration
    created_at: datetime


def _read(profile: ImportProfile) -> ImportProfileRead:
    config = parse_configuration(profile.configuration)
    return ImportProfileRead(
        id=profile.id,
        name=profile.name,
        version=profile.version,
        format=config.format,
        configuration=config,
        created_at=profile.created_at,
    )


def _workspace_not_found() -> AppError:
    return AppError("not_found", "The workspace was not found.", status_code=404)


@router.post(
    "",
    operation_id="createImportProfileVersion",
    status_code=status.HTTP_201_CREATED,
    responses=_NOT_FOUND,
)
def create_import_profile_version(
    body: ImportProfileCreate, workspace_id: WorkspaceId, session: DbSession
) -> ImportProfileRead:
    """Store a new immutable version (``latest + 1``; 1 for a new name)."""
    try:
        with session.begin():
            profile = create_profile_version(
                session, workspace_id=workspace_id, name=body.name, configuration=body.configuration
            )
            session.refresh(profile)
            return _read(profile)
    except WorkspaceNotFoundError:
        raise _workspace_not_found() from None


@router.get("", operation_id="listImportProfiles", responses=_NOT_FOUND)
def list_import_profiles(
    workspace_id: WorkspaceId,
    session: DbSession,
    name: Annotated[str | None, Query(min_length=1, max_length=120)] = None,
    latest_only: bool = False,
) -> list[ImportProfileRead]:
    """All stored versions (ordered by name, version), or only the latest per name."""
    try:
        with session.begin():
            rows = list_profiles(
                session, workspace_id=workspace_id, name=name, latest_only=latest_only
            )
            return [_read(row) for row in rows]
    except WorkspaceNotFoundError:
        raise _workspace_not_found() from None


@router.get("/{profile_id}", operation_id="getImportProfile", responses=_NOT_FOUND)
def get_import_profile(
    profile_id: uuid.UUID, workspace_id: WorkspaceId, session: DbSession
) -> ImportProfileRead:
    try:
        with session.begin():
            profile = get_profile(session, workspace_id=workspace_id, profile_id=profile_id)
            if profile is None:
                raise AppError("not_found", "The import profile was not found.", status_code=404)
            return _read(profile)
    except WorkspaceNotFoundError:
        raise _workspace_not_found() from None
