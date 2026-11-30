from __future__ import annotations

import hashlib
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from typer.testing import CliRunner

import cse.web.routes as web_routes
from cse.api.app import create_app
from cse.api.ratelimit import RateLimiter
from cse.cli import app as cli_app
from cse.config import Settings, get_settings
from cse.db import session_scope
from cse.evals import feedback_rows, load_gold
from cse.extraction import SignalCandidate
from cse.jobs import JobQueue
from cse.models import Account, Feedback, Run, Signal, utcnow
from cse.repositories import AccountRepo, FeedbackRepo, ScoreRepo, SignalRepo
from cse.scoring import ScoreResult
from cse.warehouse import refresh_warehouse, run_select
from tests.test_brief import populate

HTMX_SHA256 = "e209dda5c8235479f3166defc7750e1dbcd5a5c1808b7792fc2e6733768fb447"


def _score(tier: str, score: int) -> ScoreResult:
    return ScoreResult(
        score=score,
        tier=tier,
        frameworks=["ISO 27001"],
        reasons=["ISO 27001 appears in 1 post"],
        next_action="Call.",
    )


@pytest.fixture
def ui(settings, seeded):
    populate(seeded)
    with session_scope(seeded) as s:
        scores = ScoreRepo(s)
        for dom, tier, val in (("acme.example", "hot", 90), ("beta.example", "cold", 5)):
            acc = AccountRepo(s).get_by_domain(dom)
            assert acc is not None
            scores.add(acc.id, _score(tier, val), "rules", f"h-{dom}")
    return TestClient(create_app(settings, seeded)), seeded


def token_of(client: TestClient, path: str = "/ui/accounts/acme.example") -> str:
    html = client.get(path).text
    m = re.search(r'"X-CSRF-Token":\s*"([^"]+)"', html)
    assert m, "csrf token not embedded in the page"
    return m.group(1)


def post_fb(client, domain="acme.example", label="warm", note="", token=None, **headers):
    data = {"label": label, "note": note}
    h = {"X-CSRF-Token": token or token_of(client)}
    h.update(headers)
    return client.post(f"/ui/accounts/{domain}/feedback", data=data, headers=h)


# --- rendering -----------------------------------------------------------------------------------
def test_overview_renders_counts_and_hot_accounts(ui):
    client, _ = ui
    r = client.get("/ui/")
    assert r.status_code == 200 and "Hot accounts" in r.text
    assert "Acme Fintech" in r.text and "beta.example" not in r.text  # cold is not in the hot list
    assert re.search(
        r'<a class="card hot" href="/ui/accounts\?tier=hot"><span class="n">1</span>', r.text
    )
    assert client.get("/ui", follow_redirects=False).status_code == 307


def test_security_headers_only_on_the_ui(ui):
    client, _ = ui
    for path in ("/ui/", "/ui/static/app.css", "/ui/accounts/nope.example"):
        h = client.get(path).headers
        assert (
            "script-src 'self'" in h["content-security-policy"]
            and "frame-ancestors 'none'" in h["content-security-policy"]
        )
        assert h["x-content-type-options"] == "nosniff"
    assert client.get("/ui/").headers["x-frame-options"] == "DENY"
    assert client.get("/ui/").headers["cache-control"] == "no-store"
    assert "content-security-policy" not in client.get("/health").headers


def test_assets_are_vendored_pinned_and_nothing_loads_from_a_cdn(ui):
    client, _ = ui
    js = client.get("/ui/static/htmx.min.js")
    assert js.status_code == 200 and hashlib.sha256(js.content).hexdigest() == HTMX_SHA256
    assert client.get("/ui/static/app.css").status_code == 200
    templates = Path(web_routes.WEB_DIR / "templates").glob("*.html")
    for t in templates:
        text = t.read_text(encoding="utf-8")
        assert not re.search(r'(?:src|href)=["\']https?://', text), t.name
        assert "<script>" not in text and "onclick=" not in text and "style=" not in text, t.name
    assert "allowEval" in client.get("/ui/").text


def test_accounts_page_filters_and_htmx_partial(ui):
    client, _ = ui
    full = client.get("/ui/accounts?tier=hot")
    assert "Acme Fintech" in full.text and "Beta Auto" not in full.text and "<html" in full.text
    part = client.get("/ui/accounts?country=at", headers={"HX-Request": "true"})
    assert "Beta Auto" in part.text and "Acme Fintech" not in part.text and "<html" not in part.text
    assert part.headers["vary"] == "HX-Request"
    assert client.get("/ui/accounts?tier=bogus").status_code == 422
    assert client.get("/ui/accounts?q=acme").text.count("Acme Fintech") >= 1


def test_pagination_links_appear_when_there_are_many_accounts(ui):
    client, factory = ui
    with session_scope(factory) as s:
        for i in range(30):
            s.add(Account(domain=f"x{i:02d}.example", name=f"Extra {i:02d}", country="DE"))
    first = client.get("/ui/accounts").text
    assert "Next &rarr;" in first and "offset=25" in first and "Previous" not in first
    second = client.get("/ui/accounts?offset=25").text
    assert "Previous" in second and "offset=0" in second


def test_account_detail_shows_reasons_brief_citations_and_roles(ui):
    client, _ = ui
    r = client.get("/ui/accounts/ACME.example")
    assert r.status_code == 200
    for needle in (
        "Why this tier",
        "ISO 27001 appears in 1 post",
        "Brief",
        "Your verdict",
        "Likely buying committee",
    ):
        assert needle in r.text
    assert 'class="cite" href="https://boards.example/acme/jobs/1"' in r.text
    assert "verified" in r.text and "Dropped" not in r.text  # only verified claims are rendered
    missing = client.get("/ui/accounts/<img src=x>.example")
    assert (
        missing.status_code == 404
        and "&lt;img" in missing.text
        and "<img src=x>" not in missing.text
    )


def test_untrusted_text_is_escaped_and_unsafe_links_are_not_rendered(ui):
    client, factory = ui
    with session_scope(factory) as s:
        acc = AccountRepo(s).get_by_domain("acme.example")
        assert acc is not None
        acc.name = "<script>alert(1)</script>Acme"
        SignalRepo(s).add_new(
            acc.id,
            [
                SignalCandidate(
                    "framework_mention",
                    "javascript:alert(1)",
                    '<img src=x onerror=alert(1)> "SOC 2"',
                    "SOC 2",
                )
            ],
        )
    for path in ("/ui/accounts/acme.example", "/ui/", "/ui/accounts"):
        html = client.get(path).text
        assert "<script>alert" not in html and "<img src=x" not in html
        assert 'href="javascript:' not in html.lower()
    assert (
        "&lt;script&gt;alert(1)&lt;/script&gt;Acme" in client.get("/ui/accounts/acme.example").text
    )


def test_runs_page_shows_runs_queue_and_dead_letters(ui):
    client, factory = ui
    with session_scope(factory) as s:
        s.add(
            Run(
                kind="pipeline",
                status="partial",
                counts={"collected": 8, "failed": 2, "new_signals": 5},
            )
        )
        q = JobQueue(s)
        q.enqueue("bad", max_attempts=1)
    from cse.jobs import Worker

    Worker(factory, {"bad": lambda p: 1 / 0}, worker_id="w", poll_interval=0.01).run_once()
    html = client.get("/ui/runs").text
    assert "partial" in html and "Dead letters" in html and "ZeroDivisionError" in html
    assert "cse dlq --requeue" in html


# --- feedback: CSRF, validation, persistence ------------------------------------------------------
def test_feedback_without_a_valid_csrf_token_is_rejected(ui):
    client, factory = ui
    r = client.post("/ui/accounts/acme.example/feedback", data={"label": "hot"})
    assert r.status_code == 403 and "CSRF" in r.text
    client.get("/ui/")  # now the cookie exists, but the header is missing / wrong
    assert (
        client.post("/ui/accounts/acme.example/feedback", data={"label": "hot"}).status_code == 403
    )
    bad = client.post(
        "/ui/accounts/acme.example/feedback",
        data={"label": "hot"},
        headers={"X-CSRF-Token": "x" * 40},
    )
    assert bad.status_code == 403
    with session_scope(factory) as s:
        assert s.scalars(select(Feedback)).all() == []


def test_cross_origin_posts_are_rejected_even_with_a_valid_token(ui):
    client, factory = ui
    token = token_of(client)
    r = post_fb(client, token=token, Origin="https://evil.example")
    assert r.status_code == 403
    assert post_fb(client, token=token, Origin="null").status_code == 403
    assert post_fb(client, token=token, Origin="http://testserver").status_code == 200
    with session_scope(factory) as s:
        assert len(s.scalars(select(Feedback)).all()) == 1


def test_feedback_is_stored_with_the_score_it_judged_and_latest_wins(ui):
    client, factory = ui
    token = token_of(client)
    assert "Saved" in post_fb(client, label="warm", token=token).text
    assert "Saved" in post_fb(client, label="hot", note="already talking to them", token=token).text
    with session_scope(factory) as s:
        rows = s.scalars(select(Feedback).order_by(Feedback.id)).all()
        assert [r.label for r in rows] == ["warm", "hot"]
        assert (rows[0].tier_at_time, rows[0].scorer, rows[0].source) == ("hot", "rules", "ui")
        assert rows[0].score_id is not None
        acme = AccountRepo(s).get_by_domain("acme.example")
        assert acme is not None
        assert FeedbackRepo(s).latest_by_account()[acme.id].label == "hot"
        summ = FeedbackRepo(s).summary()
        assert summ["accounts"] == 1 and summ["agree"] == 1 and summ["agreement"] == 1.0
    page = client.get("/ui/accounts/acme.example").text
    assert "Previous verdicts" in page and "already talking to them" in page


def test_note_is_redacted_collapsed_and_truncated(ui):
    client, factory = ui
    token = token_of(client)
    note = "mail me at jane.doe@corp.com or +49 30 1234567\n\nplease " + "x" * 400
    post_fb(client, label="cold", note=note, token=token)
    with session_scope(factory) as s:
        stored = s.scalars(select(Feedback)).one().note
    assert "jane.doe@corp.com" not in stored and "1234567" not in stored
    assert "[email]" in stored and "[phone]" in stored and "\n" not in stored and len(stored) <= 240


def test_invalid_input_is_rejected_cleanly(ui):
    client, factory = ui
    token = token_of(client)
    assert post_fb(client, label="maybe", token=token).status_code == 422
    big = client.post(
        "/ui/accounts/acme.example/feedback",
        data={"label": "hot", "note": "n" * 5000},
        headers={"X-CSRF-Token": token},
    )
    assert big.status_code == 413
    assert post_fb(client, domain="nope.example", token=token).status_code == 404
    with session_scope(factory) as s:
        assert s.scalars(select(Feedback)).all() == []


def test_feedback_is_rate_limited(ui, monkeypatch):
    client, _ = ui
    monkeypatch.setattr(web_routes, "_feedback_limiter", RateLimiter(2, 60))
    token = token_of(client)
    codes = [post_fb(client, label="warm", token=token).status_code for _ in range(4)]
    assert codes == [200, 200, 429, 429]


def test_feedback_page_summarises_human_verdicts(ui):
    client, _ = ui
    token = token_of(client)
    post_fb(
        client, domain="acme.example", label="warm", note="too big", token=token
    )  # disagrees with hot
    post_fb(client, domain="beta.example", label="cold", token=token)  # agrees with cold
    html = client.get("/ui/feedback").text
    assert "accounts reviewed" in html and "too big" in html and "disagree" in html
    assert "50%" in html and "(1/2)" in html


def test_ui_can_be_disabled(settings, seeded):
    s = Settings(**{**settings.model_dump(), "ui_enabled": False})
    client = TestClient(create_app(s, seeded))
    assert client.get("/ui/").status_code == 404 and client.get("/health").status_code == 200


# --- feedback becomes evaluation data ----------------------------------------------------------------
def _give(ui, domain, label, note=""):
    client, _ = ui
    assert (
        post_fb(client, domain=domain, label=label, note=note, token=token_of(client)).status_code
        == 200
    )


def test_feedback_rows_are_gold_rows_and_drive_eval_cli(ui, settings, monkeypatch, tmp_path):
    _give(ui, "acme.example", "hot", "calling Monday")
    _give(ui, "beta.example", "warm")
    _, factory = ui
    with session_scope(factory) as s:
        rows = feedback_rows(s)
    assert {(r.domain, r.label, r.split, r.source) for r in rows} == {
        ("acme.example", "hot", "feedback", "human-feedback"),
        ("beta.example", "warm", "feedback", "human-feedback"),
    }
    monkeypatch.setenv("CSE_DATABASE_URL", settings.database_url)
    get_settings.cache_clear()
    runner = CliRunner()
    out = runner.invoke(cli_app, ["eval", "--feedback"])
    assert out.exit_code == 0 and '"all"' in out.output and '"n": 2' in out.output
    assert '"n": 2' in out.output
    export = tmp_path / "fb.csv"
    res = runner.invoke(cli_app, ["feedback", "export", "--out", str(export)])
    assert res.exit_code == 0 and '"rows": 2' in res.output
    loaded = load_gold(export)  # round-trips through the normal gold loader
    assert {r.domain: r.label for r in loaded} == {"acme.example": "hot", "beta.example": "warm"}
    summ = runner.invoke(cli_app, ["feedback", "summary"])
    assert '"accounts": 2' in summ.output
    get_settings.cache_clear()


def test_eval_feedback_with_no_verdicts_exits_with_a_hint(settings, factory, monkeypatch):
    monkeypatch.setenv("CSE_DATABASE_URL", settings.database_url)
    get_settings.cache_clear()
    r = CliRunner().invoke(cli_app, ["eval", "--feedback"])
    get_settings.cache_clear()
    assert r.exit_code == 2 and "no feedback yet" in r.output


def test_warehouse_gets_feedback_without_the_note(ui, tmp_path):
    _give(ui, "acme.example", "cold", "secret reasoning with details")
    _give(ui, "beta.example", "cold")
    _, factory = ui
    path = tmp_path / "w.duckdb"
    with session_scope(factory) as s:
        out = refresh_warehouse(s, path)
    assert out["rows"]["fact_feedback"] == 2
    cols = {
        c
        for (c,) in run_select(
            path,
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'fact_feedback'",
        )[1]
    }
    assert "note" not in cols
    agreement = run_select(
        path, "SELECT scorer, verdicts, agree, false_hot, missed_hot FROM v_feedback_agreement"
    )[1]
    assert agreement == [("rules", 2, 1, 1, 0)]  # acme was shown hot but judged cold; beta agreed


def test_feedback_counter_and_database_constraint(ui):
    from sqlalchemy.exc import IntegrityError

    from cse import metrics

    client, factory = ui
    before = metrics.REGISTRY.get_sample_value("cse_feedback_total", {"label": "warm"}) or 0
    _give(ui, "acme.example", "warm")
    assert (
        metrics.REGISTRY.get_sample_value("cse_feedback_total", {"label": "warm"}) or 0
    ) == before + 1
    with pytest.raises(IntegrityError), session_scope(factory) as s:
        acme = AccountRepo(s).get_by_domain("acme.example")
        assert acme is not None
        s.add(Feedback(account_id=acme.id, label="maybe", created_at=utcnow()))
    with session_scope(factory) as s, pytest.raises(ValueError):
        FeedbackRepo(s).add(1, "maybe")
    assert Signal and client  # keep imports honest


# --- security-review regressions ----------------------------------------------------------------------
def test_unknown_host_headers_are_refused_dns_rebinding(ui):
    client, _ = ui
    assert client.get("/ui/", headers={"host": "evil.example:8000"}).status_code == 400
    assert client.get("/health", headers={"host": "evil.example"}).status_code == 400
    assert client.get("/metrics", headers={"host": "attacker.test"}).status_code == 400
    assert client.get("/ui/", headers={"host": "localhost:8000"}).status_code == 200
    assert client.get("/health", headers={"host": "api:8000"}).status_code == 200  # compose service


def test_forged_or_foreign_csrf_cookies_are_rejected(ui):
    client, factory = ui
    # a cookie another local service planted (cookies ignore ports) has no valid signature
    forged = "A" * 32 + "." + "0" * 32
    client.cookies.set("cse_csrf", forged, path="/ui")
    r = client.post(
        "/ui/accounts/acme.example/feedback",
        data={"label": "hot"},
        headers={"X-CSRF-Token": forged},
    )
    assert r.status_code == 403
    # a token signed with a different secret is just as invalid
    from cse.web.security import new_token

    other = new_token("some-other-secret")
    client.cookies.set("cse_csrf", other, path="/ui")
    r = client.post(
        "/ui/accounts/acme.example/feedback", data={"label": "hot"}, headers={"X-CSRF-Token": other}
    )
    assert r.status_code == 403 and r.headers["hx-refresh"] == "true"
    with session_scope(factory) as s:
        assert s.scalars(select(Feedback)).all() == []
    client.cookies.clear()
    assert token_of(client)  # a fresh signed token is issued and works


def test_guards_run_before_any_account_lookup(ui):
    client, _ = ui
    assert (
        client.post("/ui/accounts/nope.example/feedback", data={"label": "hot"}).status_code == 403
    )
    assert (
        client.post("/ui/accounts/acme.example/feedback", data={"label": "hot"}).status_code == 403
    )
    token = token_of(client)
    assert post_fb(client, domain="nope.example", token=token).status_code == 404


def test_oversized_bodies_are_cut_off_without_content_length(ui):
    client, factory = ui
    token = token_of(client)

    def chunks():
        yield b"label=hot&note=" + b"a" * 3000
        yield b"b" * 3000  # 6 KB total, streamed with no Content-Length

    r = client.post(
        "/ui/accounts/acme.example/feedback", content=chunks(), headers={"X-CSRF-Token": token}
    )
    assert r.status_code == 413
    with session_scope(factory) as s:
        assert s.scalars(select(Feedback)).all() == []


def test_verdict_is_bound_to_the_score_the_reviewer_saw(ui):
    client, factory = ui
    page = client.get("/ui/accounts/acme.example").text
    seen = int(re.search(r'name="score_id" value="(\d+)"', page).group(1))
    with session_scope(factory) as s:  # a rescore lands while the page is open
        acme = AccountRepo(s).get_by_domain("acme.example")
        assert acme is not None
        ScoreRepo(s).add(acme.id, _score("cold", 5), "rules", "newer")
    token = token_of(client)
    r = client.post(
        "/ui/accounts/acme.example/feedback",
        data={"label": "hot", "score_id": str(seen)},
        headers={"X-CSRF-Token": token},
    )
    assert r.status_code == 200
    with session_scope(factory) as s:
        fb = s.scalars(select(Feedback)).one()
        assert (fb.score_id, fb.tier_at_time) == (seen, "hot")  # judged the hot score it was shown
    # a score id from another account, or garbage, is refused
    with session_scope(factory) as s:
        beta = AccountRepo(s).get_by_domain("beta.example")
        assert beta is not None
        foreign = ScoreRepo(s).latest(beta.id)
        assert foreign is not None
        foreign_id = foreign.id
    for bad in (str(foreign_id), "abc", "99999999999999999999"):
        resp = client.post(
            "/ui/accounts/acme.example/feedback",
            data={"label": "hot", "score_id": bad},
            headers={"X-CSRF-Token": token},
        )
        assert resp.status_code == 422, bad


def test_control_characters_and_obfuscated_emails_never_reach_storage(ui):
    client, factory = ui
    token = token_of(client)
    r = client.post(
        "/ui/accounts/acme.example/feedback",
        data={
            "label": "cold",
            "note": "call\x00 jane at acme dot com or jane (at) acme [dot] org\x07",
        },
        headers={"X-CSRF-Token": token},
    )
    assert r.status_code == 200
    with session_scope(factory) as s:
        note = s.scalars(select(Feedback)).one().note
    assert "\x00" not in note and "\x07" not in note
    assert (
        "jane at acme dot com" not in note
        and "acme [dot] org" not in note
        and note.count("[email]") == 2
    )


def test_history_restore_gets_the_full_page_and_vary_is_appended(ui):
    client, _ = ui
    restore = client.get(
        "/ui/accounts?tier=hot",
        headers={"HX-Request": "true", "HX-History-Restore-Request": "true"},
    )
    assert "<html" in restore.text and "Hot accounts" not in restore.text
    frag = client.get("/ui/accounts?tier=hot", headers={"HX-Request": "true"})
    assert "<html" not in frag.text and "HX-Request" in frag.headers["vary"]
    assert '"includeIndicatorStyles":false' in client.get("/ui/").text
