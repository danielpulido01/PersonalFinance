"""``GET /api/v1/jobs/{id}``: sanitized job status (ids, states and codes only)."""

from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import APIRouter
from pydantic import BaseModel

from app.auth.deps import CurrentWorkspace
from app.core.db import DbSession
from app.core.errors import AppError, ErrorResponse
from app.jobs.enums import JobState
from app.jobs.models import Job
from app.jobs.queue import get_job

router = APIRouter(prefix="/jobs", tags=["jobs"])


class JobRead(BaseModel):
    id: uuid.UUID
    job_type: str
    state: JobState
    attempts: int
    max_attempts: int
    next_run_at: datetime
    error_code: str | None
    created_at: datetime
    finished_at: datetime | None

    @classmethod
    def of(cls, job: Job) -> JobRead:
        return cls(
            id=job.id,
            job_type=job.job_type,
            state=job.state,
            attempts=job.attempts,
            max_attempts=job.max_attempts,
            next_run_at=job.next_run_at,
            error_code=job.error_code,
            created_at=job.created_at,
            finished_at=job.finished_at,
        )


@router.get(
    "/{job_id}",
    operation_id="getJob",
    responses={404: {"model": ErrorResponse, "description": "Not found"}},
)
def get_job_route(job_id: uuid.UUID, workspace: CurrentWorkspace, db: DbSession) -> JobRead:
    with db.begin():
        job = get_job(db, job_id, workspace_id=workspace.id)
        if job is None:
            raise AppError("not_found", "The job was not found.", status_code=404)
        return JobRead.of(job)
