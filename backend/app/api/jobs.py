"""``GET /api/v1/jobs/{id}``: sanitized job status (ids, states and codes only)."""

from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import APIRouter

from app.auth.deps import CurrentWorkspace
from app.core.db import DbSession
from app.core.errors import AppError, error_responses
from app.core.read_model import ReadModel
from app.jobs.enums import JobState
from app.jobs.queue import get_job

router = APIRouter(prefix="/jobs", tags=["jobs"])


class JobRead(ReadModel):
    id: uuid.UUID
    job_type: str
    state: JobState
    attempts: int
    max_attempts: int
    next_run_at: datetime
    error_code: str | None
    created_at: datetime
    finished_at: datetime | None


@router.get(
    "/{job_id}",
    operation_id="getJob",
    responses=error_responses(404),
)
def get_job_route(job_id: uuid.UUID, workspace: CurrentWorkspace, db: DbSession) -> JobRead:
    with db.begin():
        job = get_job(db, job_id, workspace_id=workspace.id)
        if job is None:
            raise AppError("not_found", "The job was not found.", status_code=404)
        return JobRead.model_validate(job)
