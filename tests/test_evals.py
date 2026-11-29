from __future__ import annotations

import csv

import pytest
from sqlalchemy import select
from typer.testing import CliRunner

from cse.adapters.base import JobPost
from cse.cli import app as cli_app
from cse.config import get_settings
from cse.db import session_scope
from cse.evals import (
    GoldRow,
    cohen_kappa,
    evaluate,
    evaluate_scorer,
    gold_inputs,
    load_gold,
    prf,
    summary_line,
)
from cse.extraction import SignalCandidate, extract_signals, is_grc_role
from cse.models import Account, Signal
from cse.repositories import AccountRepo, SignalRepo
from cse.scoring import RulesScorer, ScoringInput
from cse.scoring.base import ChangeFacts
from cse.services.score import build_scoring_input, score_accounts


def test_prf_and_kappa_known_values():
    assert prf(3, 1, 1) == pytest.approx((0.75, 0.75, 0.75))
    assert prf(0, 0, 0) == (0.0, 0.0, 0.0)
    labels = ["hot", "hot", "cold", "cold"]
    assert cohen_kappa(labels, labels) == 1.0
    assert cohen_kappa(labels, ["cold", "cold", "hot", "hot"]) == -1.0
    # classic textbook case: 20 agree of 25 -> kappa 0.4
    a = ["hot"] * 20 + ["cold"] * 5
    b = ["hot"] * 15 + ["cold"] * 5 + ["cold"] * 5
    assert 0 < cohen_kappa(a, b) < 1


def test_weighted_kappa_penalises_distant_disagreements_more():
    gold = ["hot", "warm", "cold", "warm"]
    near = ["warm", "warm", "cold", "warm"]  # hot->warm: one step
    far = ["cold", "warm", "cold", "warm"]  # hot->cold: two steps
    assert cohen_kappa(gold, near, weighted=True) > cohen_kappa(gold, far, weighted=True)
    with pytest.raises(ValueError):
        cohen_kappa([], [])


def test_evaluate_confusion_and_per_class_metrics():
    gold = ["hot", "hot", "warm", "warm", "cold", "cold"]
    pred = ["hot", "warm", "warm", "hot", "cold", "cold"]
    m = evaluate(gold, pred)
    assert m["accuracy"] == pytest.approx(4 / 6)
    assert m["confusion"]["hot"] == {"cold": 0, "warm": 1, "hot": 1}  # type: ignore[index]
    per = m["per_class"]
    assert per["hot"]["precision"] == pytest.approx(0.5)  # type: ignore[index]
    assert per["hot"]["recall"] == pytest.approx(0.5)  # type: ignore[index]
    assert per["cold"]["f1"] == 1.0  # type: ignore[index]
    assert "hot P/R/F1=0.50/0.50/0.50" in summary_line(m)
    assert m["pred_distribution"] == {"hot": 2, "warm": 2, "cold": 2}


def _write_gold(path, rows):
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["domain", "split", "gold_label", "label_source", "rationale"])
        w.writerows(rows)


def test_load_gold_validates(tmp_path):
    p = tmp_path / "gold.csv"
    _write_gold(p, [["A.io", "tuning", "Hot", "x", "r"], ["b.io", "held_out", "cold", "x", "r"]])
    rows = load_gold(p)
    assert rows[0] == GoldRow("a.io", "tuning", "hot", "x", "r")
    _write_gold(p, [["a.io", "tuning", "lukewarm", "x", "r"]])
    with pytest.raises(ValueError):
        load_gold(p)
    _write_gold(p, [["a.io", "validation", "hot", "x", "r"]])
    with pytest.raises(ValueError):
        load_gold(p)


def test_repo_gold_file_is_consistent_with_split_and_review_sheet():
    gold = load_gold("evals/gold.csv")
    assert len(gold) == 40
    assert (
        sum(r.split == "held_out" for r in gold) == 15
        and sum(r.split == "tuning" for r in gold) == 25
    )
    with open("evals/split.csv", encoding="utf-8", newline="") as f:
        split = {r["domain"]: r["split"] for r in csv.DictReader(f)}
    assert split == {r.domain: r.split for r in gold}
    with open("evals/to_review.csv", encoding="utf-8", newline="") as f:
        review = list(csv.DictReader(f))
    assert {r["domain"] for r in review} == set(split)
    text = open("evals/to_review.csv", encoding="utf-8").read().lower()
    assert " tier" not in text and "score" not in text  # blind sheet carries no model output


def test_evaluate_scorer_on_db_and_cli(seeded, settings, monkeypatch, tmp_path):
    with session_scope(seeded) as s:
        acc = AccountRepo(s).get_by_domain("acme.example")
        assert acc is not None
        from cse.models import utcnow

        acc.last_collected_at = utcnow()
        acc.job_count = 20
        sigs = SignalRepo(s)
        sigs.add_new(
            acc.id,
            [
                SignalCandidate(
                    "framework_mention", "https://x/1", "ISO 27001 programme", "ISO 27001"
                ),
                SignalCandidate("framework_mention", "https://x/1", "SOC 2 audits", "SOC 2"),
                SignalCandidate("security_hiring", "https://x/1", "Head of GRC"),
            ],
        )
        s.flush()
        inp = build_scoring_input(s, acc)
    inp_ = inp
    assert inp.frameworks_in_security_roles == ["ISO 27001", "SOC 2"]  # same posting as the role
    assert inp.grc_roles == ["Head of GRC"] and inp.security_role_count == 1
    p = tmp_path / "gold.csv"
    _write_gold(
        p,
        [
            ["acme.example", "tuning", RulesScorer().score(inp_).tier, "t", "r"],
            ["beta.example", "held_out", "cold", "t", "r"],
        ],
    )
    rows = load_gold(p)
    with session_scope(seeded) as s:
        inputs = gold_inputs(s, rows)
        assert set(inputs) == {"acme.example", "beta.example"}
        m = evaluate_scorer(rows, inputs, lambda i: RulesScorer().score(i).tier, "tuning")
        assert m["n"] == 1 and m["accuracy"] == 1.0
    monkeypatch.setenv("CSE_DATABASE_URL", settings.database_url)
    get_settings.cache_clear()
    out = CliRunner().invoke(cli_app, ["eval", "--gold", str(p), "--split", "tuning"])
    get_settings.cache_clear()
    assert out.exit_code == 0 and '"accuracy": 1.0' in out.output


def test_extra_domains_are_llm_scored_even_outside_top_n(seeded):
    calls: list[str] = []

    class Chain:
        stats = {"reasons_checked": 0, "reasons_unsupported": 0}

        def score(self, inp: ScoringInput):
            calls.append(inp.domain)
            return RulesScorer().score(inp), "claude_code"

    from cse.models import utcnow

    with session_scope(seeded) as s:
        for a in s.query(Account).all():
            a.last_collected_at = utcnow()
        score_accounts(s)
        counts = score_accounts(
            s,
            Chain(),
            llm_top_n=0,
            llm_extra_domains=frozenset({"beta.example"}),  # type: ignore[arg-type]
        )
    assert (
        calls == ["beta.example"] and counts["llm_scored"] == 1
    )  # extra domains alone run the LLM stage
    calls.clear()
    with session_scope(seeded) as s:
        counts = score_accounts(
            s,
            Chain(),
            llm_top_n=1,
            llm_extra_domains=frozenset({"beta.example"}),
            force=True,  # type: ignore[arg-type]
        )
    assert set(calls) == {"acme.example", "beta.example"} and counts["llm_scored"] == 2


# --- enterprise-language false positives, GRC titles, stale-signal pruning ------------------------
def _posts(*items: tuple[str, str]):
    return [JobPost(t, f"https://x/{i}", d) for i, (t, d) in enumerate(items)]


def test_enterprise_language_ignores_procurement_and_sales_job_families():
    sigs = extract_signals(
        _posts(
            ("Procurement Specialist", "Own supplier negotiations and vendor risk assessments."),
            ("Account Executive", "Sell to enterprise customers; answer security questionnaires."),
            ("Purchasing Manager", "Manage third-party risk management for suppliers."),
        )
    )
    assert not [s for s in sigs if s.type == "enterprise_language"]


def test_enterprise_language_keeps_buyer_side_diligence_wording():
    sigs = extract_signals(
        _posts(
            ("Senior Security Engineer", "You will complete customer security questionnaires."),
            ("Third Party Risk Manager", "Run vendor risk assessments and TPRM reviews."),
            ("Compliance Lead", "Drive audit readiness for our SOC 2 report."),
        )
    )
    assert len([s for s in sigs if s.type == "enterprise_language"]) == 3


@pytest.mark.parametrize(
    "text",
    [
        "We sell to enterprise customers",
        "regulated industries experience is a plus",
        "work with Procurement on infrastructure",
        "develop third-party security products",
    ],
)
def test_generic_wording_is_not_enterprise_language(text):
    assert not [
        s
        for s in extract_signals(_posts(("Backend Engineer", text)))
        if s.type == "enterprise_language"
    ]


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Head of GRC & Assurance", True),
        ("Data Protection Officer", True),
        ("Senior Security GRC Manager", True),
        ("Information Security Risk Analyst", True),
        ("AML Compliance Officer", False),
        ("Credit Risk Manager", False),
        ("Global Trade Compliance Manager", False),
        ("Security Engineer", False),
    ],
)
def test_is_grc_role(title, expected):
    assert is_grc_role(title) is expected


def test_replace_current_adds_and_removes_stale_signals(seeded):
    old = SignalCandidate("security_hiring", "https://x/old", "Old Role")
    keep = SignalCandidate("security_hiring", "https://x/keep", "Keep Role")
    new = SignalCandidate("security_hiring", "https://x/new", "New Role")
    with session_scope(seeded) as s:
        acc = AccountRepo(s).get_by_domain("acme.example")
        assert acc is not None
        repo = SignalRepo(s)
        assert repo.replace_current(acc.id, [old, keep]) == (2, 0)
        assert repo.replace_current(acc.id, [keep, new]) == (1, 1)  # old closed, new opened
        assert repo.replace_current(acc.id, [keep, new]) == (0, 0)  # idempotent
        assert {x.snippet for x in repo.for_account(acc.id)} == {"Keep Role", "New Role"}
        assert repo.replace_current(acc.id, []) == (0, 2)  # board emptied
        assert s.query(Signal).count() == 0


# --- rules: guideline-driven features ---------------------------------------------------------
def inp(**kw) -> ScoringInput:
    return ScoringInput(**{"domain": "a.io", "name": "A", "industry": "SaaS", **kw})


def test_large_org_cap_and_hot_gate():
    base = {
        "framework_counts": {"ISO 27001": 3, "SOC 2": 3},
        "security_hiring_titles": ["Head of GRC", "Security Engineer"],
        "grc_roles": ["Head of GRC"],
        "enterprise_mentions": 1,
        "has_trust_page": False,
        "has_security_txt": False,
    }
    small = RulesScorer().score(inp(**base, job_count=50))
    big = RulesScorer().score(inp(**base, job_count=771))
    assert small.tier == "hot" and big.tier == "warm" and big.score == 69
    assert any("very large organisation" in r for r in big.reasons)
    no_programme = {
        "framework_counts": {"ISO 27001": 3, "SOC 2": 3},
        "security_hiring_titles": [f"Security Engineer {i}" for i in range(5)],
        "enterprise_mentions": 1,
    }
    assert RulesScorer().score(inp(**no_programme)).tier == "hot"  # gate is off by default
    gated = RulesScorer({"hot_gate": 1}).score(inp(**no_programme))
    assert gated.tier == "warm" and any("no programme-level evidence" in r for r in gated.reasons)


def test_programme_and_grc_bonuses_and_change_points_use_history_only():
    r0 = RulesScorer({"programme_bonus": 15}).score(inp(framework_counts={"SOC 2": 1}))
    r1 = RulesScorer({"programme_bonus": 15}).score(
        inp(framework_counts={"SOC 2": 1}, frameworks_in_security_roles=["SOC 2"])
    )
    assert r1.score == r0.score + 15 and any("programme-level" in x for x in r1.reasons)
    g = RulesScorer().score(inp(grc_roles=["DPO"], security_hiring_titles=["DPO"]))
    assert any("dedicated GRC" in x for x in g.reasons)
    x = RulesScorer().score(inp(change=ChangeFacts(history=False, new_security_roles=["CISO"])))
    assert x.score == 0


def test_llm_gold_split_is_validated_and_works_without_llm_top(settings, factory, monkeypatch):
    monkeypatch.setenv("CSE_DATABASE_URL", settings.database_url)
    get_settings.cache_clear()
    r = CliRunner().invoke(cli_app, ["score", "--llm-gold-split", "nonsense"])
    get_settings.cache_clear()
    assert r.exit_code != 0 and "tuning, held_out or all" in r.output


def test_extra_domains_alone_trigger_the_llm_stage(seeded):
    from cse.models import utcnow

    calls: list[str] = []

    class Chain:
        stats = {"reasons_checked": 0, "reasons_unsupported": 0}

        def score(self, inp: ScoringInput):
            calls.append(inp.domain)
            return RulesScorer().score(inp), "claude_code"

    with session_scope(seeded) as s:
        for a in s.query(Account).all():
            a.last_collected_at = utcnow()
        counts = score_accounts(
            s, Chain(), llm_top_n=0, llm_extra_domains=frozenset({"beta.example"})
        )  # type: ignore[arg-type]
    assert calls == ["beta.example"] and counts["llm_scored"] == 1


def test_rules_scores_refresh_when_weights_change_but_llm_scores_are_not_shadowed(
    seeded, monkeypatch
):
    from cse.models import utcnow
    from cse.repositories import ScoreRepo
    from cse.scoring import rules as rules_mod

    with session_scope(seeded) as s:
        for a in s.query(Account).all():
            a.last_collected_at = utcnow()
        assert score_accounts(s)["scored"] == 2
        from cse.models import Score

        assert all(
            len(h) <= 64 for h in s.scalars(select(Score.input_hash))
        )  # varchar(64) on Postgres
        assert score_accounts(s)["skipped_unchanged"] == 2  # same inputs, same weights
        acme = AccountRepo(s).get_by_domain("acme.example")
        assert acme is not None
        inp = build_scoring_input(s, acme)
        ScoreRepo(s).add(acme.id, RulesScorer().score(inp), "claude_code", inp.input_hash())
        monkeypatch.setitem(rules_mod.WEIGHTS, "regulated_industry", 99)  # simulate retuning
        counts = score_accounts(s)
        assert counts["scored"] == 1 and counts["skipped_unchanged"] == 1  # beta only
        latest = ScoreRepo(s).latest(acme.id)
        assert latest is not None and latest.scorer == "claude_code"
