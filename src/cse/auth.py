"""API-key authentication: key lifecycle, scopes, signed UI sessions, secure-default checks.

Keys are `cse_` + 256 random bits, shown once and stored only as a SHA-256 digest (a high-entropy
random key needs no slow hash). Every key has scopes; `admin` implies all of them:

    read      GET API and dashboard pages
    feedback  record reviewer verdicts in the dashboard
    metrics   scrape /metrics
    admin     everything, including POST /runs

Public by design: /health (container healthcheck, no data), the HMAC-signed inbound-lead webhook
(its own authentication), static assets and the login page.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from cse.config import Settings
from cse.models import ApiKey, utcnow

SCOPES = ("read", "feedback", "metrics", "admin")
KEY_PREFIX = "cse_"
SESSION_COOKIE = "cse_session"
INSECURE_SECRETS = {"", "dev-secret", "change-me", "changeme", "secret"}
LOOPBACK = {"127.0.0.1", "localhost", "::1", "[::1]"}
_TOUCH_EVERY = 60.0  # seconds between last_used_at writes per key
_touched: dict[int, float] = {}


@dataclass(frozen=True)
class Principal:
    key_id: int | None  # None for the static metrics token
    name: str
    scopes: frozenset[str]

    def allows(self, scope: str) -> bool:
        return "admin" in self.scopes or scope in self.scopes


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def new_key() -> tuple[str, str, str]:
    """(plaintext key, display prefix, sha256 digest). The plaintext is never stored."""
    key = KEY_PREFIX + secrets.token_urlsafe(32)
    return key, key[:10], hash_key(key)


# --- which scope does a request need? -----------------------------------------------------------
PUBLIC_EXACT = {"/health", "/webhooks/inbound-lead", "/ui/login", "/ui/logout"}


def required_scope(method: str, path: str) -> str | None:
    """None means public. Everything not listed needs at least `read`."""
    if path in PUBLIC_EXACT or path.startswith("/ui/static/"):
        return None
    if path == "/metrics":
        return "metrics"
    if method == "POST" and path == "/runs":
        return "admin"
    if method == "POST" and path.startswith("/ui/accounts/") and path.endswith("/feedback"):
        return "feedback"
    return "read"


# --- key repository ------------------------------------------------------------------
class ApiKeyRepo:
    def __init__(self, s: Session) -> None:
        self.s = s

    def create(self, name: str, scopes: Sequence[str], days: int | None = 90) -> tuple[str, ApiKey]:
        bad = [x for x in scopes if x not in SCOPES]
        if bad or not scopes:
            raise ValueError(f"scopes must be a non-empty subset of {SCOPES}; got {list(scopes)}")
        key, prefix, digest = new_key()
        row = ApiKey(
            name=name.strip()[:64],
            prefix=prefix,
            key_hash=digest,
            scopes=sorted(set(scopes)),
            expires_at=utcnow() + timedelta(days=days) if days else None,
        )
        self.s.add(row)
        self.s.flush()
        return key, row

    def list(self) -> Sequence[ApiKey]:
        return self.s.scalars(select(ApiKey).order_by(ApiKey.id)).all()

    def get(self, key_id: int) -> ApiKey | None:
        return self.s.get(ApiKey, key_id)

    def revoke(self, key_id: int) -> bool:
        row = self.s.get(ApiKey, key_id)
        if row is None or row.revoked_at is not None:
            return False
        row.revoked_at = utcnow()
        self.s.flush()
        return True

    @staticmethod
    def usable(row: ApiKey | None) -> bool:
        if row is None or row.revoked_at is not None:
            return False
        if row.expires_at is None:
            return True
        exp = row.expires_at if row.expires_at.tzinfo else row.expires_at.replace(tzinfo=UTC)
        return exp > datetime.now(UTC)

    def authenticate(self, key: str) -> tuple[Principal | None, str]:
        """(principal, result) where result is ok | invalid | revoked | expired."""
        if not key.startswith(KEY_PREFIX) or len(key) > 200:
            return None, "invalid"
        row = self.s.scalar(select(ApiKey).where(ApiKey.key_hash == hash_key(key)))
        if row is None:
            return None, "invalid"
        return self._principal(row)

    def _principal(self, row: ApiKey) -> tuple[Principal | None, str]:
        if row.revoked_at is not None:
            return None, "revoked"
        if not self.usable(row):
            return None, "expired"
        now = time.monotonic()
        if now - _touched.get(row.id, -1e9) > _TOUCH_EVERY:  # not a write per request
            _touched[row.id] = now
            row.last_used_at = utcnow()
            self.s.flush()
        return Principal(row.id, row.name, frozenset(row.scopes or [])), "ok"

    def from_id(self, key_id: int) -> tuple[Principal | None, str]:
        row = self.s.get(ApiKey, key_id)
        return (None, "invalid") if row is None else self._principal(row)


# --- signed UI session cookie --------------------------------------------------------
_PROCESS_SECRET = secrets.token_hex(32)  # used when the configured secret is a known default


def consteq(a: str, b: str) -> bool:
    """Constant-time comparison that cannot raise on non-ASCII input."""
    return hmac.compare_digest(a.encode(), b.encode())


def derive_key(secret: str, purpose: str) -> str:
    """Independent sub-key per purpose, so a secret that is shared for one job (the webhook HMAC)
    cannot be used to forge another (session cookies, CSRF tokens)."""
    return hmac.new(secret.encode(), b"cse-key:" + purpose.encode(), hashlib.sha256).hexdigest()


def _base_secret(settings: Settings) -> str:
    # a default/blank secret is public knowledge: fall back to a random per-process one, so
    # sessions and CSRF tokens stay unforgeable (they just do not survive a restart)
    if settings.webhook_secret in INSECURE_SECRETS:
        return _PROCESS_SECRET
    return settings.webhook_secret


def session_key(settings: Settings) -> str:
    return derive_key(_base_secret(settings), "session")


def csrf_key(settings: Settings) -> str:
    return derive_key(_base_secret(settings), "csrf")


def _sig(secret: str, payload: str) -> str:
    mac = hmac.new(secret.encode(), b"session:" + payload.encode(), hashlib.sha256)
    return mac.hexdigest()[:32]


def make_session(secret: str, key_id: int, hours: int) -> str:
    expires = int(time.time()) + hours * 3600
    payload = f"{key_id}.{expires}"
    return f"{payload}.{_sig(secret, payload)}"


def read_session(secret: str, cookie: str) -> int | None:
    """The key id inside a valid, unexpired session cookie, else None."""
    parts = cookie.split(".")
    if len(parts) != 3 or not (parts[0].isdigit() and parts[1].isdigit()):
        return None
    payload = f"{parts[0]}.{parts[1]}"
    if not consteq(parts[2], _sig(secret, payload)) or int(parts[1]) < time.time():
        return None
    return int(parts[0])


def safe_next(target: str | None) -> str:
    """Post-login redirect: only same-site /ui paths (no open redirect or header injection)."""
    if any(ord(c) < 33 or ord(c) == 127 for c in target or ""):  # CR/LF, spaces, control characters
        return "/ui/"
    if target and target.startswith("/ui") and not target.startswith("//") and "\\" not in target:
        if target[3:4] in ("", "/", "?"):
            return target
    return "/ui/"


def static_token_ok(settings: Settings, presented: str) -> bool:
    token = settings.metrics_token
    return bool(token) and len(token) >= 16 and consteq(token, presented)


# --- secure defaults -----------------------------------------------------------------
def insecure_defaults(settings: Settings, host: str) -> list[str]:
    """Reasons it is unsafe to serve on `host` with these settings (empty list = fine)."""
    if host in LOOPBACK:
        return []
    problems = []
    if settings.webhook_secret in INSECURE_SECRETS:
        problems.append(
            "CSE_WEBHOOK_SECRET is a known default; run `cse init-env` or set a random value"
        )
    if not settings.auth_required:
        problems.append("CSE_AUTH_REQUIRED=false is only allowed on a loopback address")
    return problems
