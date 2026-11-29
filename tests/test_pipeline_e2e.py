"""End-to-end on fixtures: seed -> collect -> score -> sync -> alert, with no network."""

import csv
import json

import httpx
import respx
from sqlalchemy import func, select
from typer.testing import CliRunner

from cse.alerts import MarkdownReport
from cse.crm import LocalCRM
from cse.db import session_scope, upgrade_schema
from cse.models import Account, Contact, CrmSync, Run, Score, Signal
from cse.repositories import AccountRepo
from cse.scoring import build_chain
from cse.services.pipeline import Deps, create_run, execute_run
from cse.services.seed import load_seed
from tests.conftest import fast_client_factory

HOT_JOB = {
    "title": "Head of GRC and Information Security",
    "absolute_url": "https://boards.greenhouse.io/hot/jobs/1",
    "content": "&lt;p&gt;Lead our ISO 27001 and SOC 2 programme; answer security questionnaires from enterprise customers; GDPR.&lt;/p&gt;",
    "location": {"name": "Berlin"},
    "departments": [],
}
QUIET_JOB = {
    "title": "Barista",
    "absolute_url": "https://x/2",
    "content": "Coffee",
    "location": {"name": "Rome"},
}


def write_seed(tmp_path):
    p = tmp_path / "companies.csv"
    with p.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["name", "domain", "country", "industry", "ats", "board_token"])
        w.writerow(["Hot GmbH", "hot.example", "DE", "Fintech", "greenhouse", "hot"])
        w.writerow(
            ["Hot GmbH", "www.hot.example", "DE", "Fintech", "greenhouse", "hot"]
        )  # duplicate
        w.writerow(["Quiet AB", "quiet.example", "SE", "SaaS", "greenhouse", "quiet"])
        w.writerow(["Broken Ltd", "broken.example", "GB", "SaaS", "greenhouse", "broken"])
    return p


def mock_network(broken_status=500):
    respx.get("https://boards-api.greenhouse.io/v1/boards/hot/jobs").mock(
        return_value=httpx.Response(200, json={"jobs": [HOT_JOB]})
    )
    respx.get("https://boards-api.greenhouse.io/v1/boards/quiet/jobs").mock(
        return_value=httpx.Response(200, json={"jobs": [QUIET_JOB]})
    )
    respx.get("https://boards-api.greenhouse.io/v1/boards/broken/jobs").mock(
        return_value=httpx.Response(broken_status)
    )
    respx.route(host__regex=r"(hot|quiet).example").mock(return_value=httpx.Response(404))


def deps_for(settings):
    d = Deps.from_settings(settings, use_llm=False)
    d.client_factory = fast_client_factory()
    return d


@respx.mock
def test_full_run_is_correct_idempotent_and_isolates_failures(settings, factory, tmp_path):
    mock_network()
    with session_scope(factory) as s:
        stats = load_seed(s, write_seed(tmp_path))
    assert stats["duplicates_dropped"] == 1 and stats["created"] == 3

    deps = deps_for(settings)
    result = execute_run(factory, deps, create_run(factory))
    c = result["counts"]
    assert result["status"] == "partial"  # one account failed, the run still completed
    assert c["collected"] == 2 and c["failed"] == 1 and "broken.example" in result["errors"][0]
    assert c["score_scored"] == 2 and c["sync_synced"] == 2 and c["alerts_hot"] == 1

    with session_scope(factory) as s:
        hot = AccountRepo(s).get_by_domain("hot.example")
        assert (hot.has_security_txt, hot.has_trust_page, hot.job_count) == (False, False, 1)
        score = s.scalar(select(Score).where(Score.account_id == hot.id))
        assert (
            score.tier == "hot"
            and score.scorer == "rules"
            and {"ISO 27001", "SOC 2", "GDPR"} <= set(score.frameworks)
        )
        roles = {r.role for r in s.scalars(select(Contact).where(Contact.account_id == hot.id))}
        assert "Head of Security / CISO" in roles and "Data Protection Officer" in roles
        assert s.scalar(select(func.count(CrmSync.id))) == 2
        n_signals = s.scalar(select(func.count(Signal.id)))
    report = next((tmp_path / "reports").glob("alert-*.md")).read_text(encoding="utf-8")
    assert (
        "Hot GmbH" in report
        and "Quiet AB" not in report
        and "boards.greenhouse.io/hot/jobs/1" in report
    )

    # second run: nothing duplicated, unchanged accounts skipped end to end
    r2 = execute_run(factory, deps, create_run(factory))
    c2 = r2["counts"]
    assert c2["new_signals"] == 0 and c2["score_skipped_unchanged"] == 2 and c2["score_scored"] == 0
    assert c2["sync_skipped_unchanged"] == 2 and c2["sync_synced"] == 0
    with session_scope(factory) as s:
        assert s.scalar(select(func.count(Signal.id))) == n_signals
        assert s.scalar(select(func.count(Score.id))) == 2
        assert s.scalar(select(func.count(Run.id))) == 2


@respx.mock
def test_high_error_rate_sends_failure_alert(settings, factory, tmp_path):
    mock_network()
    respx.get("https://boards-api.greenhouse.io/v1/boards/quiet/jobs").mock(
        return_value=httpx.Response(500)
    )
    with session_scope(factory) as s:
        load_seed(s, write_seed(tmp_path))
    result = execute_run(factory, deps_for(settings), create_run(factory))
    assert result["counts"]["failure_alert_sent"] is True
    assert (tmp_path / "reports" / "FAILURE.md").exists()


def test_step_exception_marks_run_failed_and_alerts(settings, factory):
    deps = deps_for(settings)

    class Boom:
        name = "boom"

        async def upsert(self, records):
            raise RuntimeError("crm exploded")

    deps.crm = Boom()  # type: ignore[assignment]
    with session_scope(factory) as s:
        from cse.dedup import Company
        from cse.models import utcnow

        acc, _ = AccountRepo(s).upsert_company(
            Company("A", "a.example", "DE", "SaaS", "greenhouse", "a")
        )
        acc.last_collected_at = utcnow()
    result = execute_run(factory, deps, create_run(factory), steps=("score", "sync", "alert"))
    assert result["status"] == "failed" and "crm exploded" in result["errors"][0]
    assert result["counts"]["failure_alert_sent"] is True
    assert "crm exploded" in (settings_reports(settings) / "FAILURE.md").read_text(encoding="utf-8")
    with session_scope(factory) as s:
        assert s.scalar(select(Run.status).order_by(Run.id.desc())) == "failed"


def settings_reports(settings):
    from pathlib import Path

    return Path(settings.reports_dir)


def test_cli_end_to_end_with_sqlite(tmp_path, monkeypatch):
    from cse.cli import app
    from cse.config import get_settings

    monkeypatch.setenv("CSE_DATABASE_URL", f"sqlite:///{tmp_path / 'cli.db'}")
    monkeypatch.setenv("CSE_REPORTS_DIR", str(tmp_path / "rep"))
    get_settings.cache_clear()
    runner = CliRunner()
    seed = write_seed(tmp_path)
    r = runner.invoke(app, ["seed", "--path", str(seed)])
    assert r.exit_code == 0 and json.loads(r.stdout)["created"] == 3
    r = runner.invoke(app, ["status"])
    assert json.loads(r.stdout)["accounts"] == 3
    with respx.mock:
        mock_network()
        r = runner.invoke(app, ["collect", "--limit", "2", "--no-enrich"])
    assert r.exit_code == 0 and '"collected": 2' in r.stdout
    assert runner.invoke(app, ["score"]).exit_code == 0
    assert '"synced": 2' in runner.invoke(app, ["sync"]).stdout
    assert json.loads(runner.invoke(app, ["alert"]).stdout)["hot"] == 1
    get_settings.cache_clear()


def test_local_crm_and_markdown_defaults_are_used_without_tokens(settings):
    d = Deps.from_settings(settings)
    assert isinstance(d.crm, LocalCRM) and isinstance(d.sinks[0], MarkdownReport)
    assert build_chain(settings, use_llm=False).scorers[0].name == "rules"
    assert upgrade_schema is not None and Account is not None


def test_llm_top_n_is_stable_across_runs(factory):
    """Regression: ranking by the latest (mixed-scorer) score let the LLM set grow beyond top-N."""
    from cse.dedup import Company
    from cse.models import utcnow
    from cse.scoring import RulesScorer, ScorerChain
    from cse.services.score import score_accounts

    class FakeLLM:
        name = "claude_code"
        calls = 0

        def score(self, inp):
            FakeLLM.calls += 1
            res = RulesScorer().score(inp)
            return res.model_copy(update={"score": 60, "tier": "warm"})

    with session_scope(factory) as s:
        from cse.extraction import SignalCandidate
        from cse.repositories import SignalRepo

        for i in range(6):
            acc, _ = AccountRepo(s).upsert_company(
                Company(f"A{i}", f"a{i}.example", "DE", "SaaS", "ashby", "x")
            )
            acc.last_collected_at = utcnow()
            acc.job_count = 10
            SignalRepo(s).add_new(
                acc.id,
                [
                    SignalCandidate("framework_mention", f"https://e/{i}/{j}", f"s{j}", fw)
                    for j, fw in enumerate(["SOC 2", "ISO 27001", "TISAX"][: 1 + i % 3])
                ],
            )
    chain = ScorerChain([FakeLLM(), RulesScorer()])
    with session_scope(factory) as s:
        assert score_accounts(s, chain, llm_top_n=3)["llm_scored"] == 3
    with session_scope(factory) as s:
        again = score_accounts(s, chain, llm_top_n=3)
    assert (
        again["llm_scored"] == 0 and FakeLLM.calls == 3
    )  # LLM scores (60) < rules (>60) must not reshuffle the set
