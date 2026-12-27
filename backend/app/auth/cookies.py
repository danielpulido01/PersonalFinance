"""The session and CSRF cookies: set at login, cleared at logout and after a purge."""

from __future__ import annotations

from fastapi import Response

from app.auth.deps import CSRF_COOKIE, SESSION_COOKIE
from app.auth.service import IssuedSession
from app.core.config import Settings


def set_session_cookies(response: Response, issued: IssuedSession, settings: Settings) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        issued.token,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="strict",
        path="/api",
    )
    # Readable by the SPA, which echoes it in X-CSRF-Token on unsafe requests.
    response.set_cookie(
        CSRF_COOKIE,
        issued.csrf_token,
        httponly=False,
        secure=settings.cookie_secure,
        samesite="strict",
        path="/",
    )


def clear_session_cookies(response: Response, settings: Settings) -> None:
    for name, path, httponly in ((SESSION_COOKIE, "/api", True), (CSRF_COOKIE, "/", False)):
        response.delete_cookie(
            name, path=path, secure=settings.cookie_secure, httponly=httponly, samesite="strict"
        )
