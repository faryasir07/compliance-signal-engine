from cse.scoring import RulesScorer, ScoringInput, tier_for


def inp(**kw):
    base = dict(domain="a.com", name="A", country="DE", industry="SaaS")
    return ScoringInput(**{**base, **kw})


def test_empty_account_is_cold_with_reason():
    r = RulesScorer().score(inp())
    assert r.score == 0 and r.tier == "cold" and r.reasons


def test_strong_account_is_hot_and_explainable():
    r = RulesScorer().score(
        inp(
            framework_counts={"SOC 2": 3, "ISO 27001": 2},
            security_hiring_titles=["CISO", "GRC Lead"],
            grc_roles=["GRC Lead"],
            enterprise_mentions=1,
            job_count=120,
            has_trust_page=False,
            has_security_txt=False,
        )
    )
    assert r.tier == "hot" and r.score >= 70
    assert r.frameworks == ["ISO 27001", "SOC 2"]
    assert sum(int(x.split()[0]) for x in r.reasons) == r.score  # every point is explained


def test_caps_and_clamp():
    r = RulesScorer().score(
        inp(
            framework_counts={
                k: 1 for k in ("SOC 2", "ISO 27001", "TISAX", "NIS2", "DORA", "GDPR")
            },
            security_hiring_titles=[f"S{i}" for i in range(9)],
            enterprise_mentions=3,
            job_count=500,
            industry="Automotive",
            has_trust_page=False,
            has_security_txt=False,
        )
    )
    assert r.score <= 100


def test_tisax_automotive_bonus_and_dora_fintech_bonus():
    w = RulesScorer()
    assert (
        w.score(inp(industry="Automotive", framework_counts={"TISAX": 1})).score
        > w.score(inp(industry="SaaS", framework_counts={"TISAX": 1})).score
    )
    assert (
        w.score(inp(industry="Fintech", framework_counts={"DORA": 1})).score
        > w.score(inp(industry="SaaS", framework_counts={"DORA": 1})).score
    )


def test_trust_gap_only_when_known_false():
    base = dict(framework_counts={"GDPR": 1})
    gap = RulesScorer().score(inp(**base, has_trust_page=False, has_security_txt=False)).score
    unknown = RulesScorer().score(inp(**base, has_trust_page=None, has_security_txt=None)).score
    assert gap == unknown + 8


def test_custom_weights_and_tiers():
    assert (
        RulesScorer({"framework_SOC 2": 30}).score(inp(framework_counts={"SOC 2": 1})).score == 30
    )
    assert [tier_for(x) for x in (0, 39, 40, 69, 70, 100)] == [
        "cold",
        "cold",
        "warm",
        "warm",
        "hot",
        "hot",
    ]


def test_input_hash_changes_only_with_inputs():
    a, b = inp(job_count=5), inp(job_count=5)
    assert a.input_hash() == b.input_hash() != inp(job_count=6).input_hash()
