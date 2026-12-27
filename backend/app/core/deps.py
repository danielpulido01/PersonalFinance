"""FastAPI dependencies that carry no authentication and no private data.

Routers of every area may use them. The session, CSRF and workspace dependencies live in
:mod:`app.auth.deps`, the database session in :mod:`app.core.db`.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.db import get_session_factory


def get_settings_from_app(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


AppSettings = Annotated[Settings, Depends(get_settings_from_app)]
#: For services that open their own transactions (several, or none while they fetch).
SessionFactory = Annotated[sessionmaker[Session], Depends(get_session_factory)]
