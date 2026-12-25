"""ASGI middleware: request ids, sanitized access logging and ``Cache-Control: no-store``."""

from __future__ import annotations

import logging
import re
import time
import uuid

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.logging import request_id_var

REQUEST_ID_HEADER = "X-Request-ID"
NO_STORE = "no-store"
API_PREFIX = "/api/"

# Accept a client-supplied id only if it is short and harmless; otherwise generate one.
_SAFE_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{8,64}$")

UNMATCHED_ROUTE = "<unmatched>"

access_logger = logging.getLogger("app.access")


def _incoming_request_id(scope: Scope) -> str | None:
    for name, value in scope.get("headers", []):
        if name == b"x-request-id":
            candidate = value.decode("latin-1")
            return candidate if _SAFE_REQUEST_ID.fullmatch(candidate) else None
    return None


def _route_template(scope: Scope) -> str:
    """The matched route template (e.g. ``/api/v1/accounts/{account_id}``), never the raw path,
    so ids and free-text path segments stay out of the logs. Unmatched requests log a marker.

    FastAPI may report the route of an included router without the router's prefix, so the
    (static) prefix is recovered as the part of the raw path before the route's own match.
    """
    route = scope.get("route")
    template = getattr(route, "path", None)
    if not isinstance(template, str):
        return UNMATCHED_ROUTE
    regex = getattr(route, "path_regex", None)
    if isinstance(regex, re.Pattern):
        match = re.search(regex.pattern.removeprefix("^"), scope.get("path", ""))
        if match is not None:
            return str(scope.get("path", ""))[: match.start()] + template
    return template


class RequestContextMiddleware:
    """Assign a request id, expose it as ``X-Request-ID``, add no-store to API responses and
    emit one access log line per request (method, route template, status, duration: never the
    query string or body)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = _incoming_request_id(scope) or uuid.uuid4().hex
        scope.setdefault("state", {})["request_id"] = request_id
        token = request_id_var.set(request_id)
        path: str = scope.get("path", "")
        is_api = path.startswith(API_PREFIX)
        started = time.perf_counter()
        status_code = 500

        async def send_wrapper(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
                headers = MutableHeaders(scope=message)
                headers[REQUEST_ID_HEADER] = request_id
                if is_api:
                    headers["Cache-Control"] = NO_STORE
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            access_logger.info(
                "request",
                extra={
                    "method": scope.get("method"),
                    "path": _route_template(scope),
                    "status": status_code,
                    "duration_ms": round((time.perf_counter() - started) * 1000, 2),
                },
            )
            request_id_var.reset(token)
