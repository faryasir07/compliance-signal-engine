from datetime import UTC, datetime

from cse.adapters.base import JobPost, html_to_text
from cse.extraction import content_hash, extract_signals, is_security_role


def post(title: str, desc: str = "", url: str = "https://x/1") -> JobPost:
    return JobPost(title=title, url=url, description=desc)


def types(sigs):
    return {(s.type, s.framework) for s in sigs}


def test_framework_detection_variants():
    p = post(
        "Engineer",
        "We hold ISO/IEC 27001 and SOC-2 Type II, TISAX AL3, follow DSGVO, NIS 2 and DORA.",
    )
    t = types(extract_signals([p]))
    for fw in ("ISO 27001", "SOC 2", "TISAX", "GDPR", "NIS2", "DORA"):
        assert ("framework_mention", fw) in t


def test_dora_devops_metrics_is_not_the_regulation():
    p = post("EM", "Track traditional DORA metrics and the four keys; we also comply with DORA.")
    fw = [s for s in extract_signals([p]) if s.framework == "DORA"]
    assert len(fw) == 1 and "comply" in fw[0].snippet
    assert not [s for s in extract_signals([post("x", "Improve DORA metrics")]) if s.framework]
    assert not [
        s
        for s in extract_signals([post("x", "success via data (DORA/SPACE frameworks)")])
        if s.framework
    ]


def test_dora_is_case_sensitive_to_avoid_names():
    assert not extract_signals([post("Designer", "Our colleague Dora will help you onboard.")])


def test_security_roles_and_exclusions():
    assert is_security_role("Senior Security Engineer")
    assert is_security_role("Data Protection Officer (DPO)")
    assert not is_security_role("Account Executive, Security Products")
    assert not is_security_role("Backend Engineer")
    assert ("security_hiring", None) in types(extract_signals([post("Head of GRC")]))


def test_enterprise_language():
    sigs = extract_signals(
        [post("AE", "You will answer security questionnaires from enterprise customers.")]
    )
    assert ("enterprise_language", None) in types(sigs)


def test_hiring_velocity_buckets():
    now = datetime(2026, 1, 1, tzinfo=UTC)
    posts = [JobPost(f"Role {i}", f"https://x/{i}", posted_at=now) for i in range(27)]
    sigs = [
        s
        for s in extract_signals(posts, now=now, board_url="https://board")
        if s.type == "hiring_velocity"
    ]
    assert {s.snippet for s in sigs} == {"20+ open roles", "25+ roles published in last 30 days"}
    assert not [s for s in extract_signals(posts[:4], now=now) if s.type == "hiring_velocity"]


def test_content_hash_is_stable_and_account_scoped():
    s = extract_signals([post("CISO")])[0]
    assert content_hash(1, s) == content_hash(1, s)
    assert content_hash(1, s) != content_hash(2, s)


def test_snippets_trimmed_to_word_boundaries():
    text = "word " * 50 + "SOC 2 audit " + "tail " * 50
    s = extract_signals([post("x", text)])[0]
    assert s.snippet.startswith("…") and s.snippet.endswith("…") and "SOC 2" in s.snippet


def test_html_to_text_unescapes_greenhouse_content():
    assert html_to_text("&lt;p&gt;Hello&nbsp;&amp; welcome&lt;/p&gt;").startswith("Hello")
    assert "<" not in html_to_text("&lt;ul&gt;&lt;li&gt;SOC 2&lt;/li&gt;&lt;/ul&gt;")
