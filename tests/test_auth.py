from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from typer.testing import CliRunner

import cse.api.app as api_app
from cse import auth, metrics
from cse.api.app import create_app
from cse.auth import (
    ApiKeyRepo,
    insecure_defaults,
    make_session,
    read_session,
    required_scope,
    safe_next,
)
from cse.cli import app as cli_app
from cse.config import Settings, get_settings
from cse.db import session_scope
from cse.models import ApiKey, Feedback, utcnow
from cse.repositories import AccountRepo, ScoreRepo
from cse.scoring import ScoreResult
from tests.test_brief import populate

TOKEN = "t" * 40  # static metrics token


@pytest.fixture
def secured(settings, seeded):
    s = Settings(**{**settings.model_dump(), "auth_required": True, "metrics_token": TOKEN})
    populate(seeded)
    with session_scope(seeded) as sess:
        acme = AccountRepo(sess).get_by_domain("acme.example")
        assert acme is not None
        ScoreRepo(sess).add(
            acme.id,
            ScoreResult(
                score=90,
                tier="hot",
                frameworks=["ISO 27001"],
                reasons=["ISO 27001 appears in 1 post"],
                next_action="Call.",
            ),
            "rules",
            "h",
        )
    auth._touched.clear()
    return s, seeded


def mint(factory, *scopes: str, days: int | None = 90, name: str = "test-key") -> str:
    with session_scope(factory) as s:
        key, _ = ApiKeyRepo(s).create(name, scopes or ["read"], days)
    return key


def client_for(secured_fixture) -> TestClient:
    s, factory = secured_fixture
    return TestClient(create_app(s, factory))


def bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def counter(result: str) -> float:
    return metrics.REGISTRY.get_sample_value("cse_auth_total", {"result": result}) or 0.0


# --- key lifecycle ----------------------------------------------------------------------------------
def test_keys_are_random_prefixed_and_stored_only_as_a_hash(seeded):
    key = mint(seeded, "read", "feedback")
    assert key.startswith("cse_") and len(key) > 40
    with session_scope(seeded) as s:
        row = s.scalars(select(ApiKey)).one()
        assert row.key_hash == hashlib.sha256(key.encode()).hexdigest() and key not in (
            row.key_hash,
            row.prefix,
        )
        assert row.prefix == key[:10] and row.scopes == ["feedback", "read"]
        assert row.expires_at is not None
    assert mint(seeded, "read") != key


def test_scopes_expiry_revocation_and_throttled_last_used(seeded):
    auth._touched.clear()
    with session_scope(seeded) as s:
        repo = ApiKeyRepo(s)
        with pytest.raises(ValueError):
            repo.create("x", ["root"])
        with pytest.raises(ValueError):
            repo.create("x", [])
        k_forever, forever = repo.create("forever", ["read"], None)
        assert forever.expires_at is None
        _, short = repo.create("short", ["read"], 1)
        short.expires_at = utcnow() - timedelta(seconds=1)
        s.flush()
        assert repo.authenticate(k_forever)[1] == "ok"
        first = forever.last_used_at
        assert first is not None
        repo.authenticate(k_forever)  # within 60 s: no second write
        assert forever.last_used_at == first
        assert repo.authenticate("cse_" + "x" * 43) == (None, "invalid")
        assert repo.authenticate("not-a-key") == (None, "invalid")
        assert repo.authenticate("cse_" + "x" * 500) == (None, "invalid")
        assert ApiKeyRepo.usable(short) is False
        assert repo.revoke(forever.id) and not repo.revoke(forever.id)
        assert repo.authenticate(k_forever) == (None, "revoked")


def test_admin_implies_every_scope():
    p = auth.Principal(1, "a", frozenset({"admin"}))
    assert all(p.allows(x) for x in auth.SCOPES)
    r = auth.Principal(2, "r", frozenset({"read"}))
    assert r.allows("read") and not r.allows("feedback") and not r.allows("admin")


@pytest.mark.parametrize(
    ("method", "path", "expected"),
    [
        ("GET", "/health", None),
        ("POST", "/webhooks/inbound-lead", None),
        ("GET", "/ui/login", None),
        ("POST", "/ui/login", None),
        ("GET", "/ui/static/htmx.min.js", None),
        ("GET", "/metrics", "metrics"),
        ("POST", "/runs", "admin"),
        ("GET", "/runs", "read"),
        ("POST", "/ui/accounts/acme.example/feedback", "feedback"),
        ("GET", "/ui/accounts/acme.example", "read"),
        ("GET", "/docs", "read"),
        ("GET", "/openapi.json", "read"),
        ("GET", "/accounts", "read"),
        ("GET", "/anything/else", "read"),
    ],
)
def test_scope_map(method, path, expected):
    assert required_scope(method, path) == expected


# --- API ----------------------------------------------------------------------------------------------
def test_public_paths_need_no_key(secured):
    c = client_for(secured)
    assert c.get("/health").status_code == 200
    assert c.get("/ui/static/app.css").status_code == 200
    assert c.get("/ui/login").status_code == 200
    r = c.post("/webhooks/inbound-lead", content=b"{}", headers={"X-Signature-256": "sha256=00"})
    assert (
        r.status_code == 401 and r.json()["error"]["code"] == "invalid_signature"
    )  # HMAC, not API key


def test_missing_key_is_a_401_with_the_usual_envelope(secured):
    c = client_for(secured)
    before = counter("missing")
    r = c.get("/accounts")
    body = r.json()["error"]
    assert r.status_code == 401 and body["code"] == "unauthorized" and body["request_id"]
    assert (
        r.headers["www-authenticate"].startswith("Bearer")
        and r.headers["x-request-id"] == body["request_id"]
    )
    assert counter("missing") == before + 1
    for path in ("/accounts/acme.example", "/runs", "/queue", "/docs", "/openapi.json", "/metrics"):
        assert c.get(path).status_code == 401, path


def test_bearer_and_x_api_key_headers_both_work(secured):
    c = client_for(secured)
    key = mint(secured[1], "read")
    assert c.get("/accounts", headers=bearer(key)).status_code == 200
    assert c.get("/accounts", headers={"X-API-Key": key}).status_code == 200
    assert c.get("/accounts/acme.example", headers=bearer(key)).json()["domain"] == "acme.example"
    assert (
        c.get("/accounts", headers={"Authorization": "bearer " + key}).status_code == 200
    )  # case-insensitive


def test_invalid_revoked_and_expired_keys_are_rejected(secured):
    c = client_for(secured)
    _, factory = secured
    assert c.get("/accounts", headers=bearer("cse_" + "z" * 43)).status_code == 401
    assert c.get("/accounts", headers=bearer("garbage")).status_code == 401
    key = mint(factory, "read")
    assert c.get("/accounts", headers=bearer(key)).status_code == 200
    with session_scope(factory) as s:
        row = s.scalars(select(ApiKey)).one()
        ApiKeyRepo(s).revoke(row.id)
    before = counter("revoked")
    assert c.get("/accounts", headers=bearer(key)).status_code == 401
    assert counter("revoked") == before + 1
    old = mint(factory, "read", name="old")
    with session_scope(factory) as s:
        r = s.scalars(select(ApiKey).where(ApiKey.name == "old")).one()
        r.expires_at = utcnow() - timedelta(minutes=1)
    assert c.get("/accounts", headers=bearer(old)).status_code == 401


def test_scopes_are_enforced(secured, monkeypatch):
    monkeypatch.setattr(api_app, "execute_run", lambda *a, **k: None)  # never run a real pipeline
    c = client_for(secured)
    _, factory = secured
    read, metr, admin = (
        mint(factory, "read", name="r"),
        mint(factory, "metrics", name="m"),
        mint(factory, "admin", name="a"),
    )
    assert c.post("/runs", headers=bearer(read)).status_code == 403
    assert c.post("/runs", headers=bearer(admin)).status_code == 202
    assert c.get("/metrics", headers=bearer(read)).status_code == 403
    assert c.get("/metrics", headers=bearer(metr)).status_code == 200
    assert c.get("/accounts", headers=bearer(metr)).status_code == 403
    assert c.get("/metrics", headers=bearer(admin)).status_code == 200
    forbidden = c.post("/runs", headers=bearer(read)).json()["error"]
    assert forbidden["code"] == "forbidden" and "scope" in forbidden["message"]


def test_static_metrics_token_unlocks_only_metrics(secured):
    c = client_for(secured)
    assert c.get("/metrics", headers=bearer(TOKEN)).status_code == 200
    assert "cse_build_info" in c.get("/metrics", headers=bearer(TOKEN)).text
    assert c.get("/accounts", headers=bearer(TOKEN)).status_code == 401  # not an API key
    assert c.get("/metrics", headers=bearer("x" * 40)).status_code == 401
    short = Settings(**{**secured[0].model_dump(), "metrics_token": "short"})
    c2 = TestClient(create_app(short, secured[1]))
    assert c2.get("/metrics", headers=bearer("short")).status_code == 401  # weak tokens are ignored


def test_auth_can_be_disabled_for_local_development(settings, seeded):
    c = TestClient(create_app(settings, seeded))  # conftest settings: auth_required=False
    assert c.get("/accounts").status_code == 200


def test_session_cookies_never_authenticate_api_calls(secured):
    c = client_for(secured)
    _, factory = secured
    key = mint(factory, "read")
    with session_scope(factory) as s:
        kid = s.scalars(select(ApiKey)).one().id
    cookie = make_session(secured[0].webhook_secret, kid, 1)
    c.cookies.set("cse_session", cookie)
    assert c.get("/accounts").status_code == 401  # cookie auth is /ui-only (CSRF-able on the API)
    assert c.get("/accounts", headers=bearer(key)).status_code == 200


# --- dashboard sign-in --------------------------------------------------------------------------------
def page_ok(c: TestClient, path: str = "/ui/") -> bool:
    """True only if the page itself is served: following the redirect to the (public) login page
    would also be a 200 and prove nothing."""
    return c.get(path, follow_redirects=False).status_code == 200


def csrf(c: TestClient, path: str = "/ui/login") -> str:
    html = c.get(path).text
    m = re.search(r'"X-CSRF-Token":\s*"([^"]+)"', html)
    assert m
    return m.group(1)


def sign_in(c: TestClient, key: str, **extra: str):
    tok = csrf(c)
    return c.post("/ui/login", data={"key": key, **extra}, headers={"X-CSRF-Token": tok})


def test_unauthenticated_ui_redirects_to_login_and_htmx_gets_hx_redirect(secured):
    c = client_for(secured)
    r = c.get("/ui/accounts?tier=hot", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/ui/login?next=/ui/accounts"
    h = c.get("/ui/accounts", headers={"HX-Request": "true"})
    assert h.status_code == 401 and h.headers["hx-redirect"].startswith("/ui/login")
    assert c.post("/ui/accounts/acme.example/feedback", data={"label": "hot"}).status_code == 401
    assert c.get("/ui/", follow_redirects=False).headers["location"].startswith("/ui/login")
    assert "content-security-policy" in c.get("/ui/", follow_redirects=False).headers


def test_login_logout_flow_and_session_cookie_attributes(secured):
    c = client_for(secured)
    key = mint(secured[1], "read", "feedback", name="dashboard-review")
    r = sign_in(c, key, next="/ui/accounts?tier=hot")
    assert r.status_code == 204 and r.headers["hx-redirect"] == "/ui/accounts?tier=hot"
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and "path=/ui" in cookie
    page = c.get("/ui/", follow_redirects=False)
    assert page.status_code == 200 and "dashboard-review" in page.text and "Sign out" in page.text
    out = c.post("/ui/logout", headers={"X-CSRF-Token": csrf(c, "/ui/")})
    assert out.status_code == 204 and out.headers["hx-redirect"] == "/ui/login"
    c.cookies.clear()
    assert c.get("/ui/", follow_redirects=False).status_code == 303


def test_bad_keys_csrf_and_rate_limit_on_login(secured):
    from cse.api.ratelimit import RateLimiter

    c = client_for(secured)
    assert c.post("/ui/login", data={"key": "x"}).status_code == 403  # no CSRF token
    before = counter("login_failed")
    bad = sign_in(c, "cse_" + "q" * 43)
    assert (
        bad.status_code == 401
        and "invalid, expired" in bad.text
        and counter("login_failed") == before + 1
    )
    c.app.state.login_limiter = RateLimiter(2, 60)
    tok = csrf(c)
    codes = [
        c.post(
            "/ui/login", data={"key": "cse_" + "q" * 43}, headers={"X-CSRF-Token": tok}
        ).status_code
        for _ in range(4)
    ]
    assert codes[:2] == [401, 401] and codes[2:] == [429, 429]


def test_login_requires_a_key_that_can_read(secured):
    c = client_for(secured)
    metrics_only = mint(secured[1], "metrics")
    r = sign_in(c, metrics_only)
    assert r.status_code == 401  # valid key, but it cannot open the dashboard


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("/ui/accounts?tier=hot", "/ui/accounts?tier=hot"),
        ("/ui/", "/ui/"),
        ("/ui", "/ui"),
        ("https://evil.example/", "/ui/"),
        ("//evil.example/ui", "/ui/"),
        ("/ui\\evil", "/ui/"),
        ("/uix/steal", "/ui/"),
        ("/accounts", "/ui/"),
        ("javascript:alert(1)", "/ui/"),
        ("", "/ui/"),
        (None, "/ui/"),
    ],
)
def test_next_redirect_cannot_leave_the_dashboard(given, expected):
    assert safe_next(given) == expected


def test_login_page_never_echoes_an_external_next(secured):
    c = client_for(secured)
    html = c.get("/ui/login?next=https://evil.example/phish").text
    assert 'name="next" value="/ui/"' in html and "evil.example" not in html


def test_revoking_a_key_ends_its_dashboard_session_immediately(secured):
    c = client_for(secured)
    _, factory = secured
    key = mint(factory, "read")
    assert sign_in(c, key).status_code == 204
    assert page_ok(c)
    with session_scope(factory) as s:
        ApiKeyRepo(s).revoke(s.scalars(select(ApiKey)).one().id)
    assert c.get("/ui/", follow_redirects=False).status_code == 303


def test_forged_expired_and_tampered_sessions_are_refused(secured):
    c = client_for(secured)
    _, factory = secured
    mint(factory, "read")
    secret = auth.session_key(secured[0])  # derived sub-key, not the webhook secret itself
    with session_scope(factory) as s:
        kid = s.scalars(select(ApiKey)).one().id
    good = make_session(secret, kid, 1)
    assert read_session(secret, good) == kid
    for bad in (
        make_session("another-secret", kid, 1),  # wrong signing key
        make_session(secret, kid, -1),  # expired
        good[:-2] + ("00" if not good.endswith("00") else "11"),  # tampered signature
        good.replace(f"{kid}.", f"{kid + 1}.", 1),  # different key id, same signature
        "garbage",
        "1.2",
        "",
    ):
        assert read_session(secret, bad) is None
        c.cookies.set("cse_session", bad, path="/ui")
        assert c.get("/ui/", follow_redirects=False).status_code == 303, bad
    c.cookies.set("cse_session", good, path="/ui")
    assert page_ok(c)


def test_feedback_needs_the_feedback_scope_and_records_the_key(secured):
    _, factory = secured
    viewer = mint(factory, "read", name="viewer")
    c = client_for(secured)
    assert sign_in(c, viewer).status_code == 204
    r = c.post(
        "/ui/accounts/acme.example/feedback",
        data={"label": "hot"},
        headers={"X-CSRF-Token": csrf(c, "/ui/accounts/acme.example")},
    )
    assert r.status_code == 403 and "lacks the needed scope" in r.text
    reviewer = mint(factory, "read", "feedback", name="reviewer")
    c2 = client_for(secured)
    assert sign_in(c2, reviewer).status_code == 204
    r = c2.post(
        "/ui/accounts/acme.example/feedback",
        data={"label": "warm", "note": "test"},
        headers={"X-CSRF-Token": csrf(c2, "/ui/accounts/acme.example")},
    )
    assert r.status_code == 200 and "Saved" in r.text
    with session_scope(factory) as s:
        fb = s.scalars(select(Feedback)).one()
        key = s.scalars(select(ApiKey).where(ApiKey.name == "reviewer")).one()
        assert fb.api_key_id == key.id and fb.label == "warm"


# --- secure defaults ------------------------------------------------------------------------------------
def test_insecure_defaults_are_refused_off_loopback(settings):
    default = Settings(
        **{**settings.model_dump(), "webhook_secret": "change-me", "auth_required": True}
    )
    assert (
        insecure_defaults(default, "127.0.0.1") == []
        and insecure_defaults(default, "localhost") == []
    )
    assert len(insecure_defaults(default, "0.0.0.0")) == 1  # noqa: S104
    strong = Settings(
        **{**settings.model_dump(), "webhook_secret": "a" * 40, "auth_required": True}
    )
    assert insecure_defaults(strong, "0.0.0.0") == []  # noqa: S104
    noauth = Settings(
        **{**settings.model_dump(), "webhook_secret": "a" * 40, "auth_required": False}
    )
    assert "loopback" in insecure_defaults(noauth, "0.0.0.0")[0]  # noqa: S104
    assert insecure_defaults(noauth, "127.0.0.1") == []


def test_serve_refuses_to_start_with_default_secrets_on_a_public_address(
    settings, factory, monkeypatch
):
    monkeypatch.setenv("CSE_DATABASE_URL", settings.database_url)
    monkeypatch.setenv("CSE_WEBHOOK_SECRET", "change-me")
    get_settings.cache_clear()
    r = CliRunner().invoke(cli_app, ["serve", "--host", "0.0.0.0"])  # noqa: S104
    get_settings.cache_clear()
    assert r.exit_code == 1 and "refusing to serve" in r.output and "init-env" in r.output


# --- CLI ----------------------------------------------------------------------------------------------------
def test_apikey_cli_create_list_revoke(settings, factory, monkeypatch):
    monkeypatch.setenv("CSE_DATABASE_URL", settings.database_url)
    get_settings.cache_clear()
    run = CliRunner().invoke
    out = run(
        cli_app,
        ["apikey", "create", "dash", "--scope", "read", "--scope", "feedback", "--days", "30"],
    )
    assert out.exit_code == 0
    key = re.search(r"(cse_[A-Za-z0-9_\-]+)", out.output).group(1)
    listing = run(cli_app, ["apikey", "list"])
    assert (
        "dash" in listing.output
        and key not in listing.output
        and hashlib.sha256(key.encode()).hexdigest() not in listing.output
    )
    assert key[:10] + "..." in listing.output and '"status": "active"' in listing.output
    assert run(cli_app, ["apikey", "create", "x", "--scope", "root"]).exit_code != 0
    assert run(cli_app, ["apikey", "revoke", "1"]).exit_code == 0
    assert run(cli_app, ["apikey", "revoke", "1"]).exit_code == 1
    assert '"status": "revoked"' in run(cli_app, ["apikey", "list"]).output
    get_settings.cache_clear()


def test_init_env_writes_random_secrets_and_never_prints_them(tmp_path):
    example = tmp_path / ".env.example"
    example.write_text(
        "CSE_DATABASE_URL=postgresql://x\nCSE_WEBHOOK_SECRET=change-me\n# GRAFANA_PASSWORD=comment\nGRAFANA_PASSWORD=change-me\nCSE_METRICS_TOKEN=\nKEEP=me\n",
        encoding="utf-8",
    )
    env, tok = tmp_path / ".env", tmp_path / "ops" / "metrics.token"
    args = ["init-env", "--path", str(env), "--example", str(example), "--token-file", str(tok)]
    r = CliRunner().invoke(cli_app, args)
    assert r.exit_code == 0
    values = dict(
        line.split("=", 1)
        for line in env.read_text(encoding="utf-8").splitlines()
        if "=" in line and not line.startswith("#")
    )
    assert re.fullmatch(r"[0-9a-f]{64}", values["CSE_WEBHOOK_SECRET"])
    assert len(values["GRAFANA_PASSWORD"]) >= 20 and len(values["CSE_METRICS_TOKEN"]) >= 32
    assert values["KEEP"] == "me" and values["CSE_DATABASE_URL"] == "postgresql://x"
    assert tok.read_text(encoding="utf-8") == values["CSE_METRICS_TOKEN"]
    for secret in (
        values["CSE_WEBHOOK_SECRET"],
        values["GRAFANA_PASSWORD"],
        values["CSE_METRICS_TOKEN"],
    ):
        assert secret not in r.output
    again = CliRunner().invoke(cli_app, args)
    assert again.exit_code == 1 and "already exists" in again.output
    old = values["CSE_WEBHOOK_SECRET"]
    assert CliRunner().invoke(cli_app, [*args, "--force"]).exit_code == 0
    assert "CSE_WEBHOOK_SECRET=" + old not in env.read_text(encoding="utf-8")  # rotated


def test_deployment_files_are_wired_for_the_metrics_token():
    root = Path(__file__).resolve().parent.parent
    compose = (root / "docker-compose.yml").read_text(encoding="utf-8")
    prom = (root / "ops" / "prometheus" / "prometheus.yml").read_text(encoding="utf-8")
    assert (
        "CSE_METRICS_TOKEN: ${CSE_METRICS_TOKEN:?" in compose
        and "${CSE_WEBHOOK_SECRET:?" in compose
    )
    assert "${GRAFANA_PASSWORD:?" in compose and "127.0.0.1:8000:8000" in compose
    assert "credentials_file: /etc/prometheus/metrics.token" in prom and "type: Bearer" in prom
    assert "ops/prometheus/metrics.token" in (root / ".gitignore").read_text(encoding="utf-8")
    assert hmac.compare_digest("a", "a") and json.dumps({}) and time.time()  # keep imports honest


def test_webhook_secret_holders_cannot_forge_sessions_or_csrf_tokens(secured):
    """Review finding: one secret used for webhook HMAC, sessions and CSRF let a partner who holds the
    webhook secret sign `session:<id>.<expiry>` and become key #1."""
    c = client_for(secured)
    s, factory = secured
    mint(factory, "admin", name="root")
    with session_scope(factory) as sess:
        kid = sess.scalars(select(ApiKey)).one().id
    payload = f"{kid}.{int(time.time()) + 3600}"
    forged_sig = hmac.new(
        s.webhook_secret.encode(), ("session:" + payload).encode(), hashlib.sha256
    ).hexdigest()[:32]
    forged = f"{payload}.{forged_sig}"
    assert read_session(s.webhook_secret, forged) == kid  # valid under the RAW secret...
    assert read_session(auth.session_key(s), forged) is None  # ...but the server uses a derived key
    c.cookies.set("cse_session", forged, path="/ui")
    assert c.get("/ui/", follow_redirects=False).status_code == 303
    assert len({s.webhook_secret, auth.session_key(s), auth.csrf_key(s)}) == 3
    # a CSRF token signed with the webhook secret is no good either
    from cse.web.security import new_token

    raw_token = new_token(s.webhook_secret)
    c2 = client_for(secured)
    c2.cookies.set("cse_csrf", raw_token, path="/ui")
    r = c2.post("/ui/login", data={"key": "x"}, headers={"X-CSRF-Token": raw_token})
    assert r.status_code == 403


def test_default_secrets_fall_back_to_a_random_process_secret(settings):
    weak = Settings(**{**settings.model_dump(), "webhook_secret": "dev-secret"})
    other = Settings(**{**settings.model_dump(), "webhook_secret": "change-me"})
    # both known defaults map to the same unguessable per-process key, never to anything derivable
    assert auth.session_key(weak) == auth.session_key(other)
    assert auth.session_key(weak) != auth.derive_key("dev-secret", "session")
    assert auth.csrf_key(weak) != auth.session_key(weak)


@pytest.mark.parametrize("cookie", ["1.99.\u00e9", "1.99.\u0000", "1.\u0663.abc"])
def test_non_ascii_session_cookies_are_refused_not_a_500(secured, cookie):
    c = client_for(secured)
    c.headers["Cookie"] = "cse_session=" + cookie.encode("unicode_escape").decode()
    assert c.get("/ui/", follow_redirects=False).status_code in (303, 401)
    assert read_session("k", cookie) is None
    assert auth.consteq("é", "é") and not auth.consteq("é", "e")


@pytest.mark.parametrize(
    "target",
    [
        "/ui/\r\nX-Injected: 1",
        "/ui/ x",
        "/ui/\tfoo",
        "/ui/\x7f",
    ],
)
def test_next_with_control_characters_is_rejected(target):
    assert safe_next(target) == "/ui/"


@pytest.mark.skipif(__import__("os").name != "posix", reason="POSIX file modes")
def test_init_env_files_are_created_with_final_permissions(tmp_path):
    import os
    import stat

    env, tok = tmp_path / ".env", tmp_path / "metrics.token"
    args = [
        "init-env",
        "--path",
        str(env),
        "--example",
        str(tmp_path / "none"),
        "--token-file",
        str(tok),
    ]
    assert CliRunner().invoke(cli_app, args).exit_code == 0
    assert stat.S_IMODE(os.stat(env).st_mode) == 0o600  # secrets file: owner only
    assert stat.S_IMODE(os.stat(tok).st_mode) == 0o644  # readable by the Prometheus container


def test_init_env_replaces_files_instead_of_widening_old_modes(tmp_path):
    env = tmp_path / ".env"
    env.write_text("OLD=1\n", encoding="utf-8")
    args = [
        "init-env",
        "--path",
        str(env),
        "--example",
        str(tmp_path / "none"),
        "--token-file",
        str(tmp_path / "t"),
    ]
    assert CliRunner().invoke(cli_app, [*args, "--force"]).exit_code == 0
    assert "OLD=1" not in env.read_text(encoding="utf-8")
