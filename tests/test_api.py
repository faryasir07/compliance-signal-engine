import hashlib
import hmac
import json

import pytest
from fastapi.testclient import TestClient

from cse.api.app import create_app, verify_signature
from cse.api.ratelimit import RateLimiter
from cse.db import session_scope
from cse.repositories import AccountRepo, RunRepo, ScoreRepo
from cse.scoring import ScoreResult
from cse.services.leads import InboundLeadIn, redact, region_for
from cse.services.pipeline import Deps
from tests.conftest import fast_client_factory

SECRET = "testsecret"


def sign(body: bytes, secret: str = SECRET) -> dict[str, str]:
    return {
        "X-Signature-256": "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    }


@pytest.fixture
def client(settings, seeded):
    with session_scope(seeded) as s:
        acme = AccountRepo(s).get_by_domain("acme.example")
        ScoreRepo(s).add(
            acme.id,
            ScoreResult(
                score=88, tier="hot", frameworks=["SOC 2"], reasons=["r"], next_action="call"
            ),
            "rules",
            "h",
        )
    app = create_app(settings, seeded)
    return TestClient(app)


def post_lead(client, payload, headers=None):
    body = json.dumps(payload).encode()
    return client.post(
        "/webhooks/inbound-lead", content=body, headers=sign(body) if headers is None else headers
    )


def test_health_ok_and_request_id(client):
    r = client.get("/health", headers={"X-Request-ID": "abc123"})
    assert r.status_code == 200 and r.json()["db"] == "ok" and r.headers["X-Request-ID"] == "abc123"
    assert "X-Request-ID" in client.get("/health").headers


def test_health_degraded_when_db_down(settings):
    from sqlalchemy.orm import sessionmaker

    from cse.db import make_engine

    app = create_app(settings, sessionmaker(make_engine("sqlite:////nonexistent_dir/x.db")))
    r = TestClient(app).get("/health")
    assert r.status_code == 503 and r.json()["status"] == "degraded"


def test_accounts_filters_and_pagination(client):
    r = client.get("/accounts").json()
    assert r["total"] == 2 and r["items"][0]["domain"] == "acme.example"  # scored first
    assert r["items"][0]["score"]["score"] == 88
    assert client.get("/accounts?tier=hot").json()["total"] == 1
    assert client.get("/accounts?country=at").json()["items"][0]["domain"] == "beta.example"
    assert client.get("/accounts?industry=fintech&min_score=80").json()["total"] == 1
    assert client.get("/accounts?q=beta").json()["total"] == 1
    page = client.get("/accounts?limit=1&offset=1").json()
    assert (
        len(page["items"]) == 1
        and page["total"] == 2
        and page["items"][0]["domain"] == "beta.example"
    )
    assert client.get("/accounts?tier=bogus").status_code == 422
    assert client.get("/accounts?limit=0").status_code == 422


def test_account_detail_and_404_envelope(client):
    d = client.get("/accounts/ACME.example").json()
    assert (
        d["domain"] == "acme.example"
        and d["score"]["tier"] == "hot"
        and "signals" in d
        and "roles" in d
    )
    r = client.get("/accounts/nope.io")
    assert (
        r.status_code == 404
        and r.json()["error"]["code"] == "not_found"
        and r.json()["error"]["request_id"]
    )


def test_runs_endpoints_and_background_run(client, seeded, settings):
    assert client.get("/runs/latest").status_code == 404
    assert client.get("/runs").json() == []
    deps = Deps.from_settings(settings, use_llm=False)
    deps.client_factory = fast_client_factory()
    app = create_app(settings, seeded, deps_factory=lambda: deps)
    c = TestClient(app)
    import httpx
    import respx

    with respx.mock:
        respx.get(host="boards-api.greenhouse.io").mock(
            return_value=httpx.Response(200, json={"jobs": []})
        )
        respx.get(host="api.lever.co").mock(return_value=httpx.Response(200, json=[]))
        respx.route().mock(return_value=httpx.Response(404))
        r = c.post("/runs?limit=2")
    assert r.status_code == 202
    run = c.get("/runs/latest").json()
    assert run["id"] == r.json()["run_id"] and run["status"] in {"success", "partial"}
    assert c.get("/runs").json()[0]["id"] == run["id"]


def test_post_runs_conflict_when_running(settings, seeded):
    with session_scope(seeded) as s:
        RunRepo(s).start("pipeline")
    r = TestClient(create_app(settings, seeded)).post("/runs")
    assert r.status_code == 409 and r.json()["error"]["code"] == "run_in_progress"


def test_webhook_signature_invalid_and_missing(client):
    payload = {"company_domain": "acme.example", "country": "DE"}
    assert post_lead(client, payload, {"X-Signature-256": "sha256=deadbeef"}).status_code == 401
    assert post_lead(client, payload, {}).status_code == 401
    body = json.dumps(payload).encode()
    assert post_lead(client, payload, sign(body, "wrong-secret")).status_code == 401
    assert (
        client.post(
            "/webhooks/inbound-lead", content=body, headers={"X-Signature-256": "md5=abc"}
        ).status_code
        == 401
    )


def test_webhook_valid_known_hot_account_routes_to_ae(client, seeded):
    r = post_lead(
        client,
        {
            "company_domain": "https://www.acme.example/",
            "country": "de",
            "employee_count": 80,
            "role": "CISO",
            "message": "We need SOC 2 and ISO 27001 soon",
        },
    )
    d = r.json()
    assert r.status_code == 200 and d["matched_account"] == "acme.example"
    assert (
        d["tier"] == "hot"
        and d["routed_to"] == "ae-dach"
        and d["priority"] == "P1"
        and d["sla_hours"] == 1
    )
    assert d["score"] == 100 and any("SOC 2" in x for x in d["reasons"])
    from sqlalchemy import select

    from cse.models import InboundLead

    with session_scope(seeded) as s:
        row = s.scalar(select(InboundLead))
        assert row.account_id is not None and row.routed_to == "ae-dach"


def test_webhook_unknown_company_and_privacy(client, seeded):
    r = post_lead(
        client,
        {
            "company_name": "Newco",
            "country": "SE",
            "email": "jane@newco.io",
            "full_name": "Jane Doe",
            "message": "mail me jane@newco.io or +46 70 123 45 67",
        },
    )
    d = r.json()
    assert r.status_code == 200 and d["matched_account"] is None and d["routed_to"] == "sdr-nordics"
    from sqlalchemy import select

    from cse.models import InboundLead

    with session_scope(seeded) as s:
        stored = json.dumps(s.scalar(select(InboundLead)).payload)
    assert (
        "jane" not in stored.lower()
        and "doe" not in stored.lower()
        and "[email]" in stored
        and "[phone]" in stored
    )


def test_webhook_validation_errors(client):
    assert post_lead(client, {"country": "DE"}).status_code == 422
    r = post_lead(client, {"company_name": "X", "employee_count": 0})
    assert r.status_code == 422 and r.json()["error"]["code"] == "http_error"
    body = b"not json"
    assert (
        client.post("/webhooks/inbound-lead", content=body, headers=sign(body)).status_code == 422
    )


def test_webhook_rate_limit_returns_429_with_retry_after(settings, seeded):
    settings.webhook_rate_limit = 2
    c = TestClient(create_app(settings, seeded))
    codes = [post_lead(c, {"company_name": "X"}).status_code for _ in range(3)]
    assert codes == [200, 200, 429]
    r = post_lead(c, {"company_name": "X"})
    assert r.headers["Retry-After"].isdigit() and r.json()["error"]["code"] == "rate_limited"


def test_rate_limiter_window_slides():
    t = [0.0]
    rl = RateLimiter(2, 10, clock=lambda: t[0])
    assert rl.check("a") is None and rl.check("a") is None
    assert rl.check("a") == 10 and rl.check("b") is None
    t[0] = 10.1
    assert rl.check("a") is None


def test_helpers():
    assert verify_signature("s", b"x", "sha256=" + hmac.new(b"s", b"x", hashlib.sha256).hexdigest())
    assert region_for("at") == "dach" and region_for("PL") == "cee" and region_for(None) == "global"
    assert redact("a@b.co call +49 170 1234567") == "[email] call [phone]"
    assert InboundLeadIn(company_name="X", extra_field="ignored").company_name == "X"  # type: ignore[call-arg]
