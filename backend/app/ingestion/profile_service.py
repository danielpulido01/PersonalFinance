"""Persistence of immutable, versioned import profiles (``private.import_profile``).

There is no update: saving a profile under an existing name stores ``version = latest + 1``.
Old versions stay readable so every import batch can be traced to the exact configuration it
was parsed with (a DB trigger also rejects UPDATEs of stored versions).
"""

from __future__ import annotations

import uuid

from pydantic import TypeAdapter
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.core.models import AuditEvent, Workspace
from app.ingestion.models import ImportProfile
from app.ingestion.profiles import ImportProfileRef, ProfileConfiguration

_CONFIG: TypeAdapter[ProfileConfiguration] = TypeAdapter(ProfileConfiguration)


def parse_configuration(raw: object) -> ProfileConfiguration:
    """Validate stored configuration JSON (CSV/XLSX or IBKR Flex, by ``format``)."""
    return _CONFIG.validate_python(raw)


class WorkspaceNotFoundError(LookupError):
    pass


def _require_workspace(session: Session, workspace_id: uuid.UUID) -> None:
    if session.get(Workspace, workspace_id) is None:
        raise WorkspaceNotFoundError(str(workspace_id))


def create_profile_version(
    session: Session,
    *,
    workspace_id: uuid.UUID,
    name: str,
    configuration: ProfileConfiguration,
    actor: str = "owner",
) -> ImportProfile:
    """Insert the next version of ``name`` (1 for a new name). Flushes; the caller commits."""
    _require_workspace(session, workspace_id)
    clean_name = name.strip()
    # Serialize concurrent saves of the same name within the workspace (transaction-scoped).
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"import_profile:{workspace_id}:{clean_name}"},
    )
    latest = session.scalar(
        select(func.max(ImportProfile.version)).where(
            ImportProfile.workspace_id == workspace_id, ImportProfile.name == clean_name
        )
    )
    profile = ImportProfile(
        workspace_id=workspace_id,
        name=clean_name,
        version=(latest or 0) + 1,
        format=configuration.format,
        configuration=configuration.model_dump(mode="json"),
    )
    session.add(profile)
    session.flush()
    # Audit metadata only: never the configuration contents.
    session.add(
        AuditEvent(
            workspace_id=workspace_id,
            action="import_profile.version_created",
            entity_type="import_profile",
            entity_id=profile.id,
            actor=actor,
        )
    )
    session.flush()
    return profile


def list_profiles(
    session: Session,
    *,
    workspace_id: uuid.UUID,
    name: str | None = None,
    latest_only: bool = False,
) -> list[ImportProfile]:
    _require_workspace(session, workspace_id)
    query = select(ImportProfile).where(ImportProfile.workspace_id == workspace_id)
    if name is not None:
        query = query.where(ImportProfile.name == name.strip())
    if latest_only:
        latest = (
            select(ImportProfile.name, func.max(ImportProfile.version).label("version"))
            .where(ImportProfile.workspace_id == workspace_id)
            .group_by(ImportProfile.name)
            .subquery()
        )
        query = query.join(
            latest,
            (ImportProfile.name == latest.c.name) & (ImportProfile.version == latest.c.version),
        )
    return list(session.scalars(query.order_by(ImportProfile.name, ImportProfile.version)))


def get_profile(
    session: Session, *, workspace_id: uuid.UUID, profile_id: uuid.UUID
) -> ImportProfile | None:
    _require_workspace(session, workspace_id)
    return session.scalar(
        select(ImportProfile).where(
            ImportProfile.workspace_id == workspace_id, ImportProfile.id == profile_id
        )
    )


def to_ref(profile: ImportProfile) -> ImportProfileRef:
    """Validated adapter view of a stored version (what WI-05 passes to ``adapter.parse``)."""
    return ImportProfileRef(
        name=profile.name,
        version=profile.version,
        configuration=parse_configuration(profile.configuration),
    )
