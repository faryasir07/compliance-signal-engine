from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from typer.testing import CliRunner

from cse.alerts.sinks import render_markdown
from cse.api.app import create_app
from cse.changes import State, compute_delta
from cse.cli import app as cli_app
from cse.config import get_settings
from cse.db import session_scope
from cse.extraction import SignalCandidate
from cse.models import Account, AccountSnapshot, Score
from cse.repositories import AccountRepo, ScoreRepo, SnapshotRepo
from cse.scoring import RulesScorer, ScorerChain, ScoreResult, ScoringInput
from cse.scoring.base import ChangeFacts, ScorerError
from cse.scoring.guards import apply_trend_guard, mentions_trend, strip_trend_reasons
from cse.services import alerting
from cse.services.collect import CollectResult, Target, persist
from cse.services.score import change_facts, score_accounts

T0 = datetime(2026, 3, 1, 6, 0, tzinfo=UTC)


def st(days: float = 0, **kw) -> State:
    return State(taken_at=T0 + timedelta(days=days), **kw)


# --- pure delta logic -----------------------------------------------------------------------
def test_delta_detects_new_roles_frameworks_and_pages():
    prev = st(
        0,
        job_count=50,
        security_titles=("Security Engineer",),
        framework_counts={"GDPR": 2},
        has_trust_page=False,
        has_security_txt=None,
    )
    cur = st(
        7,
        job_count=64,
        security_titles=("Head of GRC", "Security Engineer"),
        framework_counts={"GDPR": 5, "SOC 2": 1},
        has_trust_page=True,
        has_security_txt=True,
    )
    d = compute_delta(prev, cur)
    assert d.window_days == pytest.approx(7.0)
    assert d.new_security_titles == ("Head of GRC",) and d.closed_security_titles == ()
    assert d.new_frameworks == ("SOC 2",) and d.framework_growth == {"GDPR": (2, 5)}
    assert d.roles_delta == 14 and d.roles_change_significant and d.significant
    assert d.trust_page_appeared is True
    assert d.security_txt_appeared is False  # None -> True is "unknown -> known", not an appearance
    facts = " | ".join(d.facts())
    assert "Head of GRC" in facts and "SOC 2 newly mentioned" in facts
    assert "GDPR mentions grew from 2 to 5" in facts and "50 -> 64 (+14) over 7.0 days" in facts


def test_small_changes_are_noise_and_facts_never_say_velocity():
    d = compute_delta(st(0, job_count=100), st(3, job_count=104))  # +4, below both thresholds
    assert not d.roles_change_significant and not d.significant and d.facts() == []
    # 5 roles on a base of 100 is 5%: material in count, not in proportion
    assert not compute_delta(st(0, job_count=100), st(3, job_count=105)).roles_change_significant
    big = compute_delta(st(0, job_count=20), st(1, job_count=40))
    assert big.roles_change_significant
    assert not any(mentions_trend(f) for f in big.facts())


def test_closed_roles_are_reported_but_not_significant_alone():
    d = compute_delta(st(0, security_titles=("CISO",)), st(2, security_titles=()))
    assert d.closed_security_titles == ("CISO",) and not d.significant
    assert "no longer open" in d.facts()[0]


def test_naive_datetimes_from_sqlite_are_handled():
    a = State(taken_at=datetime(2026, 3, 1, 6, 0))
    b = State(taken_at=datetime(2026, 3, 2, 6, 0, tzinfo=UTC))
    assert compute_delta(a, b).window_days == pytest.approx(1.0)


# --- snapshots + collect ----------------------------------------------------------------------
def _result(acc: Account, jobs: int, fw: tuple[str, ...] = (), titles: tuple[str, ...] = ()):
    sigs = [SignalCandidate("framework_mention", f"https://x/{f}", f"{f} text", f) for f in fw]
    sigs += [SignalCandidate("security_hiring", f"https://x/{t}", t) for t in titles]
    sigs += [SignalCandidate("enterprise_language", "https://x/e", "procurement")]
    return CollectResult(
        Target(acc.id, acc.domain, "greenhouse", "tok"),
        board_url="https://board",
        job_count=jobs,
        signals=sigs,
        security_titles=len(titles),
    )


def test_persist_snapshots_are_idempotent_inside_the_interval(seeded):
    with session_scope(seeded) as s:
        acc = AccountRepo(s).get_by_domain("acme.example")
        assert acc is not None
        c1 = persist(s, [_result(acc, 30, ("SOC 2",), ("Head of GRC",))], 3600)
        c2 = persist(s, [_result(acc, 30, ("SOC 2",), ("Head of GRC",))], 3600)  # immediate re-run
        assert (c1["snapshots"], c2["snapshots"]) == (1, 0)
        snap = s.scalars(select(AccountSnapshot)).one()
        assert snap.framework_counts == {"SOC 2": 1} and snap.security_titles == ["Head of GRC"]
        assert snap.job_count == 30 and snap.enterprise_mentions == 1
        assert SnapshotRepo(s).delta(acc.id) is None  # one snapshot: no history, no deltas
        assert SnapshotRepo(s).count(acc.id) == 1


def test_second_snapshot_after_interval_produces_delta(seeded):
    with session_scope(seeded) as s:
        acc = AccountRepo(s).get_by_domain("acme.example")
        assert acc is not None
        repo = SnapshotRepo(s)
        assert repo.add_if_due(acc.id, st(0, job_count=10), 3600, now=T0)
        assert not repo.add_if_due(
            acc.id, st(0, job_count=99), 3600, now=T0 + timedelta(minutes=30)
        )
        assert repo.add_if_due(
            acc.id, st(1, job_count=30, security_titles=("CISO",)), 3600, now=T0 + timedelta(days=1)
        )
        d = repo.delta(acc.id)
        assert d is not None and d.roles_delta == 20 and d.new_security_titles == ("CISO",)
        assert d.window_days == pytest.approx(1.0)


# --- trend guard -----------------------------------------------------------------------------
@pytest.mark.parametrize(
    "text",
    [
        "High hiring velocity (170) across 171 open roles",
        "Rapid growth requiring scalable compliance",
        "Accelerating security hiring",
        "Job velocity of 20 suggests scaling",
        "momentum behind SOC 2",
        "hiring surge in security",
    ],
)
def test_trend_language_is_detected(text):
    assert mentions_trend(text)


@pytest.mark.parametrize(
    "text",
    ["171 open roles", "ISO 27001 mentioned 8 times", "Hiring a Head of GRC", "Surgeon General"],
)
def test_neutral_language_is_not_flagged(text):
    assert not mentions_trend(text)


def _res(reasons: list[str], action: str = "Call this week.") -> ScoreResult:
    return ScoreResult(
        score=80, tier="hot", frameworks=["SOC 2"], reasons=reasons, next_action=action
    )


def test_guard_drops_trend_reasons_without_history_and_keeps_them_with_history():
    inp = ScoringInput(domain="a.io", name="A", security_hiring_titles=["Head of GRC"])
    res = _res(["SOC 2 mentioned 3x", "High hiring velocity (170)"], "Ride the hiring surge.")
    out = apply_trend_guard(res, inp)
    assert out.reasons == ["SOC 2 mentioned 3x"] and "surge" not in out.next_action
    with_hist = inp.model_copy(update={"change": ChangeFacts(history=True)})
    assert apply_trend_guard(res, with_hist).reasons == res.reasons
    with pytest.raises(ScorerError):
        apply_trend_guard(_res(["Rapid growth", "velocity"]), inp)
    assert strip_trend_reasons(["velocity"], history=True) == ["velocity"]


def test_chain_falls_back_when_an_llm_only_makes_trend_claims():
    class Hype:
        name = "hype"

        def score(self, inp: ScoringInput) -> ScoreResult:
            return _res(["High hiring velocity", "Rapid growth"])

    inp = ScoringInput(domain="a.io", name="A", framework_counts={"SOC 2": 2}, job_count=200)
    res, used = ScorerChain([Hype(), RulesScorer()]).score(inp)
    assert used == "rules" and not any(mentions_trend(r) for r in res.reasons)


# --- scoring input / rules ---------------------------------------------------------------------
def test_input_hash_ignores_history_flag_and_window_but_not_real_changes():
    base = ScoringInput(domain="a.io", name="A")
    same = base.model_copy(update={"change": ChangeFacts(history=True, window_days=9.5)})
    assert base.input_hash() == same.input_hash()
    changed = base.model_copy(
        update={"change": ChangeFacts(history=True, new_security_roles=["CISO"])}
    )
    assert changed.input_hash() != base.input_hash()


def test_rules_award_change_points_only_with_history():
    base = ScoringInput(domain="a.io", name="A", framework_counts={"SOC 2": 1})
    plain = RulesScorer().score(base)
    ch = ChangeFacts(
        history=True, new_security_roles=["CISO"], new_frameworks=["ISO 27001"], open_roles_delta=12
    )
    boosted = RulesScorer().score(base.model_copy(update={"change": ch}))
    assert boosted.score == plain.score + 8 + 8 + 4
    assert any("since the last snapshot" in r for r in boosted.reasons)
    # change facts without history must be ignored (defensive)
    ignored = RulesScorer().score(
        base.model_copy(update={"change": ch.model_copy(update={"history": False})})
    )
    assert ignored.score == plain.score
    assert not any(mentions_trend(r) for r in boosted.reasons + plain.reasons)


def test_change_facts_from_delta():
    assert change_facts(None) == ChangeFacts()
    d = compute_delta(st(0, job_count=20), st(2, job_count=40, security_titles=("CISO",)))
    cf = change_facts(d)
    assert cf.history and cf.open_roles_delta == 20 and cf.new_security_roles == ["CISO"]
    quiet = change_facts(compute_delta(st(0, job_count=20), st(2, job_count=22)))
    assert quiet.history and quiet.open_roles_delta == 0


def test_rescoring_only_when_changes_are_real(seeded):
    NOW = datetime.now(UTC)  # persist() stamps snapshots with the real clock
    with session_scope(seeded) as s:
        acc = AccountRepo(s).get_by_domain("acme.example")
        assert acc is not None
        persist(s, [_result(acc, 30, ("SOC 2",), ("Head of GRC",))], 0)
        score_accounts(s)
        assert score_accounts(s)["skipped_unchanged"] >= 1
        # second snapshot, nothing material changed: history flips on but the hash must not move
        SnapshotRepo(s).add_if_due(
            acc.id,
            st(1, job_count=31, security_titles=("Head of GRC",), framework_counts={"SOC 2": 1}),
            0,
            now=NOW + timedelta(days=2),
        )
        assert score_accounts(s)["scored"] == 0
        # a new security role is a real change
        SnapshotRepo(s).add_if_due(
            acc.id,
            st(
                3,
                job_count=31,
                security_titles=("CISO", "Head of GRC"),
                framework_counts={"SOC 2": 1},
            ),
            0,
            now=NOW + timedelta(days=3),
        )
        assert score_accounts(s)["scored"] == 1
        latest = ScoreRepo(s).latest(acc.id)
        assert latest is not None and any("CISO" in r for r in latest.reasons)


# --- alerts / API / CLI ------------------------------------------------------------------------
def _hot_account(s: Session, reasons: list[str]) -> Account:
    acc = AccountRepo(s).get_by_domain("acme.example")
    assert acc is not None
    s.add(
        Score(
            account_id=acc.id,
            score=90,
            tier="hot",
            frameworks=["SOC 2"],
            reasons=reasons,
            next_action="Call.",
            scorer="claude_code",
            input_hash="h",
        )
    )
    s.flush()
    return acc


def test_alert_never_shows_trend_claims_without_history_and_shows_changes_with_it(seeded):
    with session_scope(seeded) as s:
        acc = _hot_account(s, ["SOC 2 mentioned 3x", "High hiring velocity (170) across 171 roles"])
        SnapshotRepo(s).add_if_due(acc.id, st(0, job_count=20), 0, now=T0)
        report = alerting.build_report(s, 1)  # one snapshot only
        assert report.items[0].reasons == ["SOC 2 mentioned 3x"] and report.items[0].why_now == []
        assert report.totals["with_history"] == 0 and report.movers == []
        md = render_markdown(report)
        assert "velocity" not in md.lower() and "first snapshot" in md

        SnapshotRepo(s).add_if_due(
            acc.id,
            st(7, job_count=45, security_titles=("Head of GRC",)),
            0,
            now=T0 + timedelta(days=7),
        )
        report = alerting.build_report(s, 2)
        item = report.items[0]
        assert any("Head of GRC" in f for f in item.why_now)
        assert any("20 -> 45" in f for f in item.why_now)
        assert report.totals["with_history"] == 1 and report.movers[0][1] == "acme.example"
        md = render_markdown(report)
        assert "**What changed**" in md and "## Changed since the previous snapshot" in md
        assert "High hiring velocity" in " ".join(item.reasons)  # allowed now: two snapshots exist


def test_changes_endpoint_and_cli(settings, seeded, monkeypatch):
    with session_scope(seeded) as s:
        acc = AccountRepo(s).get_by_domain("acme.example")
        assert acc is not None
        SnapshotRepo(s).add_if_due(acc.id, st(0, job_count=10), 0, now=T0)
    client = TestClient(create_app(settings, seeded))
    r = client.get("/accounts/acme.example/changes").json()
    assert (r["snapshots"], r["history"], r["facts"]) == (1, False, [])
    with session_scope(seeded) as s:
        acc = AccountRepo(s).get_by_domain("acme.example")
        assert acc is not None
        SnapshotRepo(s).add_if_due(acc.id, st(2, job_count=40), 0, now=T0 + timedelta(days=2))
    r = client.get("/accounts/acme.example/changes").json()
    assert r["history"] and r["significant"] and r["window_days"] == pytest.approx(2.0, abs=0.01)
    assert client.get("/accounts/nope.io/changes").status_code == 404

    monkeypatch.setenv("CSE_DATABASE_URL", settings.database_url)
    get_settings.cache_clear()
    out = CliRunner().invoke(cli_app, ["changes"])
    get_settings.cache_clear()
    assert (
        out.exit_code == 0
        and "acme.example" in out.output
        and '"accounts_with_history": 1' in out.output
    )


def test_account_snapshots_are_deleted_with_the_account(seeded):
    with session_scope(seeded) as s:
        acc = AccountRepo(s).get_by_domain("acme.example")
        assert acc is not None
        SnapshotRepo(s).add_if_due(acc.id, st(0), 0, now=T0)
        s.delete(acc)
        s.flush()
        assert s.scalars(select(AccountSnapshot)).all() == []


def test_factory_fixture_is_a_sessionmaker(seeded: sessionmaker[Session]):
    assert callable(seeded)


def test_empty_board_after_a_populated_one_does_not_wipe_stored_signals(seeded):
    from cse.repositories import SignalRepo

    with session_scope(seeded) as s:
        acc = AccountRepo(s).get_by_domain("acme.example")
        assert acc is not None
        persist(s, [_result(acc, 30, ("SOC 2",), ("Head of GRC",))], 0)
        before = len(SignalRepo(s).for_account(acc.id))
        assert before > 0
        glitch = _result(acc, 0)
        glitch.signals = []  # board came back empty without an error
        counts = persist(s, [glitch], 0)
        assert counts["stale_signals_removed"] == 0
        assert len(SignalRepo(s).for_account(acc.id)) == before
        # a populated board that merely changed still prunes what closed
        persist(s, [_result(acc, 5, ("ISO 27001",))], 0)
        names = {x.framework for x in SignalRepo(s).for_account(acc.id) if x.framework}
        assert names == {"ISO 27001"}
