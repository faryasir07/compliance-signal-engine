"""UI hardening: CSRF (cookie + header, constant-time compare), same-origin check, response headers.

The dashboard writes data (reviewer feedback), so every POST must prove it came from a page this
server rendered. API-key authentication for all routes arrives in the hardening step; until then
the UI binds to loopback by default and these controls limit what a hostile web page could make a
browser do.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from urllib.parse import urlsplit

from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import Response

CSRF_COOKIE = "cse_csrf"
CSRF_HEADER = "X-CSRF-Token"

CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
)
UI_HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cache-Control": "no-store",
}


def _sign(secret: str, nonce: str) -> str:
    return hmac.new(secret.encode(), nonce.encode(), hashlib.sha256).hexdigest()[:32]


def new_token(secret: str) -> str:
    """`nonce.signature`: a cookie planted by another local service (cookies ignore ports) cannot
    be forged without the server secret, which prevents token fixation."""
    nonce = secrets.token_urlsafe(24)
    return f"{nonce}.{_sign(secret, nonce)}"


def valid_token(secret: str, token: str) -> bool:
    nonce, _, sig = token.partition(".")
    return bool(nonce) and hmac.compare_digest(sig.encode(), _sign(secret, nonce).encode())


def csrf_token_for(request: Request, secret: str) -> tuple[str, bool]:
    """The caller's token (from the cookie, or a fresh one) and whether to set it as a cookie."""
    existing = request.cookies.get(CSRF_COOKIE, "")
    if existing and valid_token(secret, existing):
        return existing, False
    return new_token(secret), True


def set_csrf_cookie(response: Response, token: str, request: Request) -> None:
    response.set_cookie(
        CSRF_COOKIE,
        token,
        httponly=True,  # the page embeds the token itself; scripts never need to read the cookie
        samesite="strict",
        secure=request.url.scheme == "https",
        path="/ui",
        max_age=60 * 60 * 12,
    )


def same_origin(request: Request) -> bool:
    """If the browser sent an Origin (it always does for cross-site POSTs), it must be this host."""
    origin = request.headers.get("origin")
    if origin is None:
        return True  # non-browser clients; the CSRF token below is still required
    host = request.headers.get("host", "")
    return origin != "null" and urlsplit(origin).netloc == host


def csrf_ok(request: Request, secret: str) -> bool:
    cookie = request.cookies.get(CSRF_COOKIE, "")
    header = request.headers.get(CSRF_HEADER, "")
    return valid_token(secret, cookie) and hmac.compare_digest(cookie.encode(), header.encode())


class UiHeadersMiddleware(BaseHTTPMiddleware):
    """Security headers for everything under /ui (HTML and its static files)."""

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        response = await call_next(request)
        if request.url.path == "/ui" or request.url.path.startswith("/ui/"):
            for k, v in UI_HEADERS.items():
                response.headers.setdefault(k, v)
            if request.url.path.startswith("/ui/static/"):
                response.headers["Cache-Control"] = "public, max-age=3600"
        return response
