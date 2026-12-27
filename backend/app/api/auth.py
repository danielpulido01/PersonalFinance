"""Auth endpoints (public by design: status, first-run setup, login; plus me/logout).

Every route here still passes the router-level :func:`app.auth.deps.verify_origin` check.
``/auth/me`` and ``/auth/logout`` require a session explicitly (``CurrentAuth``).
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Request, Response, status
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy.exc import IntegrityError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.auth.cookies import clear_session_cookies, set_session_cookies
from app.auth.deps import (
    SESSION_COOKIE,
    CurrentAuth,
    WorkspaceContext,
    get_current_workspace,
)
from app.auth.models import OwnerAccount
from app.auth.passwords import MAX_PASSWORD_LENGTH, MIN_PASSWORD_LENGTH
from app.auth.ratelimit import client_key, login_limiter
from app.auth.service import (
    IssuedSession,
    OwnerExistsError,
    authenticate,
    issue_session,
    owner_exists,
    resolve_session,
    revoke_session,
    setup_owner,
)
from app.core.db import DbSession
from app.core.deps import AppSettings
from app.core.errors import AppError
from app.core.models import Workspace
from app.core.timezones import TimeZoneName

router = APIRouter(prefix="/auth", tags=["auth"])

Username = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._-]+$")]


class AuthStatusResponse(BaseModel):
    setup_required: bool
    authenticated: bool


class SetupRequest(BaseModel):
    username: Username
    password: SecretStr = Field(min_length=MIN_PASSWORD_LENGTH, max_length=MAX_PASSWORD_LENGTH)
    workspace_name: str = Field(min_length=1, max_length=100)
    home_currency: Literal["USD", "CRC"] = "USD"
    timezone: TimeZoneName | None = Field(
        default=None, description='IANA time zone that decides "today"; UTC when omitted.'
    )


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: SecretStr = Field(min_length=1, max_length=MAX_PASSWORD_LENGTH)


class WorkspaceResponse(BaseModel):
    id: str
    name: str
    home_currency: str
    book_currency: str
    timezone: str

    @classmethod
    def of(cls, ws: WorkspaceContext | Workspace) -> WorkspaceResponse:
        return cls(
            id=str(ws.id),
            name=ws.name,
            home_currency=ws.home_currency,
            book_currency=ws.book_currency,
            timezone=ws.timezone,
        )


class SessionResponse(BaseModel):
    username: str
    workspace: WorkspaceResponse
    idle_expires_at: datetime
    absolute_expires_at: datetime


def _session_response(issued: IssuedSession, username: str, ws: Workspace) -> SessionResponse:
    return SessionResponse(
        username=username,
        workspace=WorkspaceResponse.of(ws),
        idle_expires_at=issued.session.idle_expires_at,
        absolute_expires_at=issued.session.absolute_expires_at,
    )


@router.get("/status", operation_id="getAuthStatus")
def get_auth_status(request: Request, db: DbSession, settings: AppSettings) -> AuthStatusResponse:
    """Whether first-run setup is needed and whether the caller has a live session."""
    token = request.cookies.get(SESSION_COOKIE)
    with db.begin():
        setup_required = not owner_exists(db)
        authenticated = bool(token) and resolve_session(db, token or "", settings) is not None
    return AuthStatusResponse(setup_required=setup_required, authenticated=authenticated)


@router.post(
    "/setup",
    operation_id="setupOwner",
    status_code=status.HTTP_201_CREATED,
    responses={409: {"description": "An owner already exists"}},
)
def post_setup(
    body: SetupRequest, response: Response, db: DbSession, settings: AppSettings
) -> SessionResponse:
    """First-run only: create the single owner and their workspace, and log in."""
    try:
        with db.begin():
            owner = setup_owner(
                db,
                username=body.username,
                password=body.password.get_secret_value(),
                workspace_name=body.workspace_name,
                home_currency=body.home_currency,
                timezone=body.timezone or "UTC",
            )
            issued = issue_session(db, owner, settings)
            workspace = db.get_one(Workspace, owner.workspace_id)
    except (OwnerExistsError, IntegrityError) as exc:
        raise AppError(
            "owner_exists", "The owner account is already set up.", status_code=409
        ) from exc
    set_session_cookies(response, issued, settings)
    return _session_response(issued, owner.username, workspace)


@router.post(
    "/login",
    operation_id="login",
    responses={401: {"description": "Invalid credentials"}, 429: {"description": "Throttled"}},
)
def post_login(
    body: LoginRequest,
    request: Request,
    response: Response,
    db: DbSession,
    settings: AppSettings,
) -> SessionResponse:
    limiter = login_limiter(request)
    client = client_key(request)
    retry_after = limiter.retry_after(client)
    if retry_after is not None:
        raise StarletteHTTPException(429, headers={"Retry-After": str(retry_after)})
    with db.begin():
        owner = authenticate(db, username=body.username, password=body.password.get_secret_value())
        if owner is None:
            issued = None
        else:
            issued = issue_session(db, owner, settings)
            workspace = db.get_one(Workspace, owner.workspace_id)
    if owner is None or issued is None:
        limiter.record_failure(client)
        raise AppError(
            "invalid_credentials", "The username or password is incorrect.", status_code=401
        )
    limiter.reset(client)
    set_session_cookies(response, issued, settings)
    return _session_response(issued, owner.username, workspace)


@router.get("/me", operation_id="getCurrentSession")
def get_me(auth: CurrentAuth, db: DbSession) -> SessionResponse:
    workspace = get_current_workspace(auth, db)
    return SessionResponse(
        username=auth.username,
        workspace=WorkspaceResponse.of(workspace),
        idle_expires_at=auth.idle_expires_at,
        absolute_expires_at=auth.absolute_expires_at,
    )


@router.post("/logout", operation_id="logout", status_code=status.HTTP_204_NO_CONTENT)
def post_logout(auth: CurrentAuth, db: DbSession, settings: AppSettings) -> Response:
    with db.begin():
        owner = db.get_one(OwnerAccount, auth.owner_id)
        revoke_session(db, auth.session_id, owner)
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    clear_session_cookies(response, settings)
    return response
