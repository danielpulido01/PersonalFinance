"""Liveness endpoint. Non-sensitive: reveals no configuration, data or dependency details."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel

from app import __version__

router = APIRouter(tags=["health"])


class HealthResponse(BaseModel):
    status: Literal["ok"]
    version: str


@router.get("/health", operation_id="getHealth")
def get_health() -> HealthResponse:
    return HealthResponse(status="ok", version=__version__)
