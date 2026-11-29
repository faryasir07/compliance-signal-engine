from __future__ import annotations

import pytest

from cse.scoring import RulesScorer, ScorerChain, ScorerError, ScoreResult, ScoringInput
from cse.scoring.base import ChangeFacts
from cse.scoring.factcheck import (
    check_reason,
    check_reasons,
    filter_supported,
    supported_rate,
)


def acct(**kw) -> ScoringInput:
    base = dict(
        domain="ebury.com",
        name="Ebury",
        country="GB",
        industry="Fintech",
        job_count=171,
        has_trust_page=False,
        has_security_txt=True,
        framework_counts={"DORA": 9, "ISO 27001": 8, "SOC 2": 7},
        security_hiring_titles=["Compliance Officer", "Information Security Manager"],
        security_role_count=4,
        enterprise_mentions=3,
    )
    return ScoringInput(**{**base, **kw})


@pytest.mark.parametrize(
    "reason",
    [
        "DORA (9 mentions) is a binding regulation for fintech",
        "ISO 27001 (8) and SOC 2 (7) co-appear in job posts",
        "Hiring 'Compliance Officer' and 'Information Security Manager' roles",
        "171 open roles at a Fintech company",
        "Four open security roles are advertised",
        "No public trust page despite compliance activity",
        "Security questionnaires appear in postings",
    ],
)
def test_true_claims_are_supported(reason):
    c = check_reason(reason, acct())
    assert c.supported, c.problems
    assert c.anchors


@pytest.mark.parametrize(
    ("reason", "needle"),
    [
        ("High hiring velocity (170) across 171 open roles", "170"),  # the original bad reason
        ("TISAX audit demand in automotive", "TISAX"),
        ("NIS2 deadline drives remediation", "NIS2"),
        ("Hiring a 'Chief Information Security Officer'", "not an open"),
        ("Active search for a CISO to own the programme", "ciso"),
        ("Trust page is live and detailed", "contradicts"),
        ("security.txt is missing", "contradicts"),
        ("Hiring 25 compliance roles", "25"),
        ("Compliance demand grew 40% year on year", "%"),
        ("Regulated EU companies need tooling to operationalise controls", "no checkable claim"),
    ],
)
def test_false_or_unanchored_claims_are_rejected(reason, needle):
    c = check_reason(reason, acct())
    assert not c.supported
    assert any(needle.lower() in p.lower() for p in c.problems), c.problems


def test_unknown_flags_cannot_be_claimed():
    c = check_reason("No trust page published", acct(has_trust_page=None))
    assert not c.supported and "unknown" in c.problems[0]


def test_years_framework_numbers_and_point_prefixes_do_not_count_as_numbers():
    inp = acct()
    assert check_reason("DORA applies from 2025", inp).supported
    assert check_reason("+12 public job posts mention DORA (9x)", inp).supported
    assert check_reason("ISO 27001 and SOC 2 co-appear", inp).supported


def test_change_facts_numbers_are_allowed():
    inp = acct(change=ChangeFacts(history=True, window_days=7.0, open_roles_delta=14))
    assert check_reason("Open roles up by 14 over 7 days", inp).supported
    assert not check_reason("Open roles up by 15 over 7 days", inp).supported


def test_supported_rate_and_filter():
    inp = acct()
    reasons = ["DORA (9 mentions) applies", "Velocity of 170", "Regulated markets need tooling"]
    checks = check_reasons(reasons, inp)
    assert supported_rate(checks) == pytest.approx(1 / 3)
    assert supported_rate([]) == 1.0
    res = ScoreResult(
        score=80, tier="hot", frameworks=["DORA"], reasons=reasons, next_action="Call."
    )
    kept, dropped = filter_supported(res, inp)
    assert kept.reasons == ["DORA (9 mentions) applies"] and dropped == 2
    same, none_dropped = filter_supported(kept, inp)
    assert same is kept and none_dropped == 0
    with pytest.raises(ValueError):
        filter_supported(res.model_copy(update={"reasons": ["Velocity of 170"]}), inp)


class FakeLLM:
    name = "claude_code"

    def __init__(self, reasons: list[str]) -> None:
        self.reasons = reasons

    def score(self, inp: ScoringInput) -> ScoreResult:
        return ScoreResult(
            score=82, tier="hot", frameworks=[], reasons=self.reasons, next_action="Call."
        )


def test_chain_drops_unsupported_llm_reasons_and_counts_them():
    inp = acct()
    chain = ScorerChain(
        [FakeLLM(["SOC 2 (7) appears", "Hiring 25 compliance roles"]), RulesScorer()]
    )
    res, used = chain.score(inp)
    assert used == "claude_code" and res.reasons == ["SOC 2 (7) appears"]
    assert chain.stats == {"reasons_checked": 2, "reasons_unsupported": 1}


def test_chain_falls_back_to_rules_when_nothing_is_backed_and_rules_are_never_checked():
    inp = acct()
    chain = ScorerChain(
        [FakeLLM(["Market tailwinds are strong", "TISAX is coming"]), RulesScorer()]
    )
    res, used = chain.score(inp)
    assert used == "rules" and chain.failures == {"claude_code": 1}
    assert chain.stats["reasons_unsupported"] == 2
    with pytest.raises(ScorerError):
        ScorerChain([FakeLLM(["Market tailwinds"])]).score(inp)


# --- reviewer-driven regressions ----------------------------------------------------------------
@pytest.mark.parametrize(
    ("reason", "ok"),
    [
        ("No TISAX evidence found in job posts", True),  # TISAX absent: the claim is true
        ("No SOC 2 evidence found in job posts", False),  # SOC 2 is stored: the claim is false
        ("There is no CISO role open", True),
        ("No Compliance Officer is hiring", False),  # a Compliance Officer title is stored
        ("Has no trust page despite compliance activity", True),
        ("Has a trust page but no security.txt", False),  # trust page absent, security.txt present
    ],
)
def test_negated_claims_are_checked_per_claim(reason, ok):
    assert check_reason(reason, acct()).supported is ok


def test_untracked_frameworks_are_unverifiable():
    c = check_reason("DORA (9 mentions) and HIPAA readiness", acct())
    assert not c.supported and any("HIPAA" in p for p in c.problems)


def test_filter_cleans_frameworks_and_false_next_action():
    inp = acct()
    res = ScoreResult(
        score=80,
        tier="hot",
        frameworks=["DORA", "TISAX"],
        reasons=["DORA (9 mentions) applies"],
        next_action="Pitch TISAX readiness to the CISO.",
    )
    out, dropped = filter_supported(res, inp)
    assert dropped == 0 and out.frameworks == ["DORA"]
    assert "TISAX" not in out.next_action and "CISO" not in out.next_action
    ok = res.model_copy(
        update={"next_action": "Open on DORA audit readiness.", "frameworks": ["DORA"]}
    )
    assert filter_supported(ok, inp)[0] is ok


@pytest.mark.parametrize(
    "text",
    [
        "They ramped up hiring",
        "Rising demand for SOC 2",
        "Growing security team",
        "headcount doubled",
        "Spike in postings",
        "scaling up the team",
        "increasing audit burden",
        "grew by 30",
    ],
)
def test_more_trend_phrasings_are_caught(text):
    from cse.scoring.guards import mentions_trend

    assert mentions_trend(text)
