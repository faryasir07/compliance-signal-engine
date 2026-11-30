"""Authentication middleware: API key (Bearer / X-API-Key), static metrics token, dashboard session.

Runs inside the request-id middleware so every denial carries an X-Request-ID, and outside the
route handlers so no endpoint can forget to check. Sessions are accepted only under /ui (an API
call authenticated by a cookie would be CSRF-able).
"""

from __future__ import annotations

from urllib.parse import quote

from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response

from cse import metrics
from cse.auth import (
    SESSION_COOKIE,
    ApiKeyRepo,
    Principal,
    read_session,
    required_scope,
    session_key,
    static_token_ok,
)
from cse.config import Settings
from cse.logging import get_logger

log = get_logger("auth")


def presented_key(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    if auth[:7].lower() == "bearer ":
        return auth[7:].strip()
    return request.headers.get("x-api-key", "").strip()


def _identify_sync(request: Request, settings: Settings) -> tuple[Principal | None, str]:
    path = request.url.path
    key = presented_key(request)
    if key:
        if path == "/metrics" and static_token_ok(settings, key):
            return Principal(None, "metrics-token", frozenset({"metrics"})), "ok"
        with request.app.state.session_factory() as s:
            principal, result = ApiKeyRepo(s).authenticate(key)
            s.commit()
        return principal, result
    cookie = request.cookies.get(SESSION_COOKIE, "")
    if cookie and (path == "/ui" or path.startswith("/ui/")):
        key_id = read_session(session_key(settings), cookie)
        if key_id is not None:
            with request.app.state.session_factory() as s:  # live lookup: revocation is immediate
                principal, result = ApiKeyRepo(s).from_id(key_id)
                s.commit()
            return principal, result
        return None, "invalid"
    return None, "missing"


def _deny(request: Request, status: int, result: str) -> Response:
    metrics.AUTH.labels(result).inc()
    path = request.url.path
    log.warning("auth_denied", path=path, method=request.method, result=result)
    login = "/ui/login?next=" + quote(request.url.path, safe="/")
    if path == "/ui" or path.startswith("/ui/"):
        if request.headers.get("HX-Request") == "true":
            return Response(status_code=401, headers={"HX-Redirect": login})
        if request.method in ("GET", "HEAD") and status == 401:
            return RedirectResponse(login, status_code=303)
        text = "Sign in required" if status == 401 else "Forbidden: this key lacks the needed scope"
        return Response(text, status_code=status, media_type="text/plain")
    message = "authentication required" if status == 401 else "this key lacks the required scope"
    headers = {"WWW-Authenticate": 'Bearer realm="cse"'} if status == 401 else {}
    return JSONResponse(
        {
            "error": {
                "code": "unauthorized" if status == 401 else "forbidden",
                "message": message,
                "request_id": getattr(request.state, "request_id", None),
            }
        },
        status_code=status,
        headers=headers,
    )


class AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        settings: Settings = request.app.state.settings
        if not settings.auth_required:
            return await call_next(request)
        scope = required_scope(request.method, request.url.path)
        if scope is None:
            return await call_next(request)
        principal, result = await run_in_threadpool(_identify_sync, request, settings)
        if principal is None:
            return _deny(request, 401, result)
        if not principal.allows(scope):
            return _deny(request, 403, "forbidden")
        request.state.principal = principal
        metrics.AUTH.labels("ok").inc()
        return await call_next(request)
