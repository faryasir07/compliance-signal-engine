from __future__ import annotations

import json
import re
import subprocess
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from cse.api.app import create_app
from cse.brief.evidence import build_evidence
from cse.brief.models import Brief, Claim
from cse.brief.verifier import verify_brief, verify_claim
from cse.brief.writers import ClaudeBriefWriter, DeterministicWriter, parse_brief
from cse.changes import State
from cse.cli import app as cli_app
from cse.config import get_settings
from cse.db import session_scope
from cse.extraction import SignalCandidate
from cse.models import utcnow
from cse.repositories import AccountRepo, SignalRepo, SnapshotRepo
from cse.scoring.base import ScorerError
from cse.scoring.llm import ClaudeCodeScorer
from cse.services.brief import AccountNotFound, generate_brief
from cse.services.score import build_scoring_input

T0 = datetime(2026, 3, 1, 6, 0, tzinfo=UTC)
POST = "https://boards.example/acme/jobs/1"
OTHER = "https://boards.example/acme/jobs/2"


def populate(factory, with_history: bool = False):
    with session_scope(factory) as s:
        acc = AccountRepo(s).get_by_domain("acme.example")
        assert acc is not None
        acc.last_collected_at = utcnow()
        acc.job_count = 40
        acc.source_url = "https://boards.example/acme"
        acc.has_trust_page, acc.has_security_txt = False, True
        SignalRepo(s).add_new(
            acc.id,
            [
                SignalCandidate(
                    "framework_mention", POST, "Lead our ISO 27001 programme", "ISO 27001"
                ),
                SignalCandidate("framework_mention", POST, "and SOC 2 Type II audits", "SOC 2"),
                SignalCandidate("framework_mention", OTHER, "support GDPR requests", "GDPR"),
                SignalCandidate("security_hiring", POST, "Head of GRC"),
                SignalCandidate("security_hiring", OTHER, "Security Engineer"),
                SignalCandidate("enterprise_language", OTHER, "answer security questionnaires"),
            ],
        )
        if with_history:
            repo = SnapshotRepo(s)
            repo.add_if_due(acc.id, State(T0, job_count=10), 0, now=T0)
            repo.add_if_due(
                acc.id,
                State(T0, job_count=40, security_titles=("Head of GRC",)),
                0,
                now=T0 + timedelta(days=7),
            )
        s.flush()


def ctx(factory, history: bool = False):
    populate(factory, history)
    with session_scope(factory) as s:
        acc = AccountRepo(s).get_by_domain("acme.example")
        assert acc is not None
        return build_scoring_input(s, acc), build_evidence(s, acc)


def test_evidence_index_is_built_only_from_stored_data(seeded):
    inp, ev = ctx(seeded)
    kinds = [e.kind for e in ev]
    assert [e.id for e in ev] == [f"E{i}" for i in range(1, len(ev) + 1)]
    assert kinds.count("framework") == 3 and kinds.count("security_role") == 2
    assert "board" in kinds and kinds.count("enrichment") == 2 and "snapshot" not in kinds
    assert all(e.url.startswith("https://") for e in ev)
    assert any(e.kind == "enrichment" and e.snippet == "trust page: not found" for e in ev)


def test_evidence_includes_snapshot_changes_with_history(seeded):
    _, ev = ctx(seeded, history=True)
    snaps = [e for e in ev if e.kind == "snapshot"]
    assert any("Head of GRC" in e.snippet for e in snaps)
    assert any("10 -> 40" in e.snippet for e in snaps)


def test_deterministic_brief_is_fully_verified(seeded):
    inp, ev = ctx(seeded, history=True)
    inp = inp  # history flag comes from the snapshots
    vb = verify_brief(DeterministicWriter().write(inp, ev), ev, inp)
    assert vb.total >= 6 and vb.verified == vb.total, [v.problems for v in vb.dropped]
    texts = " ".join(v.claim.text for v in vb.claims + vb.talk_track)
    assert "ISO 27001 is named in 1 public job post." in texts
    assert "'Head of GRC'" in texts and "No public trust page was found" in texts
    assert "40 open roles" in texts and "10 -> 40" in texts


def test_verifier_rejects_each_kind_of_bad_citation(seeded):
    inp, ev = ctx(seeded)
    idx = {e.id: e for e in ev}
    fw = next(e for e in ev if e.kind == "framework" and e.label == "ISO 27001")
    role = next(e for e in ev if e.kind == "security_role" and e.label == "Head of GRC")
    board = next(e for e in ev if e.kind == "board")

    def bad(claim: Claim) -> list[str]:
        return verify_claim(claim, idx, inp)

    assert bad(Claim("ISO 27001 is named in 1 public job post.", [fw.id], "ISO 27001")) == []
    assert "no citation" in bad(Claim("ISO 27001 is named in 1 public job post.", []))[0]
    assert any(
        "unknown evidence" in p for p in bad(Claim("ISO 27001 is named in 1 post.", ["E999"]))
    )
    assert any(
        "quote" in p for p in bad(Claim("ISO 27001 is named in 1 post.", [fw.id], "NIS2 deadline"))
    )
    # cites an evidence that does not mention the framework named in the claim
    assert any("names SOC 2" in p for p in bad(Claim("SOC 2 is named in 1 post.", [role.id])))
    # wrong number
    assert any(
        "matches no stored count" in p
        for p in bad(Claim("ISO 27001 is named in 7 posts.", [fw.id]))
    )
    # a role title that exists but is not in the cited evidence
    assert any(
        "quoted 'Head of GRC'" in p for p in bad(Claim("Hiring a 'Head of GRC'.", [board.id]))
    )
    # a framework with no stored signal at all
    assert any("TISAX" in p for p in bad(Claim("TISAX is named in 1 post.", [fw.id])))
    # trend claim without two snapshots
    assert any(
        "trend" in p for p in bad(Claim("Hiring velocity is high at 40 open roles.", [board.id]))
    )
    assert bad(Claim("  ", [fw.id])) == ["empty claim"]


def test_cited_snippet_can_vouch_for_a_number(seeded):
    inp, ev = ctx(seeded, history=True)
    idx = {e.id: e for e in ev}
    snap = next(e for e in ev if e.kind == "snapshot" and "10 -> 40" in e.snippet)
    claim = Claim("Open roles went 10 -> 40 between snapshots.", [snap.id], "10 -> 40")
    assert verify_claim(claim, idx, inp) == []
    other = next(e for e in ev if e.kind == "board")
    assert verify_claim(Claim("Open roles went 10 -> 40 between snapshots.", [other.id]), idx, inp)


def _llm(payload: dict | str, **kw) -> ClaudeBriefWriter:
    text = payload if isinstance(payload, str) else json.dumps(payload)

    def runner(*a, **k):
        return subprocess.CompletedProcess(a, 0, stdout=json.dumps({"result": text}), stderr="")

    cc = ClaudeCodeScorer("claude", runner=runner)
    return ClaudeBriefWriter(cc)


def test_parse_brief_handles_fences_and_rejects_garbage():
    b = parse_brief(
        "a.io",
        '```json\n{"claims":[{"text":"x","cites":["E1"],"quote":null}],"talk_track":[]}\n```',
        "w",
    )
    assert b.claims[0].cites == ["E1"] and b.claims[0].quote is None
    for bad in ("no json here", '{"claims": [{"cites": []}]}', '{"claims": 5}'):
        with pytest.raises(ScorerError):
            parse_brief("a.io", bad, "w")


def test_service_with_claude_keeps_only_verified_claims(seeded):
    populate(seeded)
    with session_scope(seeded) as s:
        acc = AccountRepo(s).get_by_domain("acme.example")
        assert acc is not None
        ev = build_evidence(s, acc)
    fw = next(e for e in ev if e.label == "ISO 27001")
    sec = next(e for e in ev if e.kind == "security_role" and e.label == "Head of GRC")
    writer = _llm(
        {
            "claims": [
                {
                    "text": "ISO 27001 is named in 1 public job post.",
                    "cites": [fw.id],
                    "quote": "ISO 27001 programme",
                },
                {
                    "text": "A 'Head of GRC' role is open.",
                    "cites": [sec.id],
                    "quote": "Head of GRC",
                },
                {"text": "SOC 2 is named in 1 public job post.", "cites": [sec.id], "quote": None},
                {
                    "text": "The company is hiring at a rapid pace of 90 roles.",
                    "cites": [fw.id],
                    "quote": None,
                },
            ],
            "talk_track": [
                {"text": "Ask who owns ISO 27001 today.", "cites": [fw.id], "quote": "ISO 27001"}
            ],
        }
    )
    with session_scope(seeded) as s:
        vb, md = generate_brief(s, "acme.example", writer)
    assert vb.brief.writer == "claude_code" and vb.notes == []
    assert vb.verified == 3 and len(vb.dropped) == 2
    assert (
        "## Dropped claims" in md
        and "`SOC 2 is named in 1 public job post.`" in md
        and "rapid pace" in md.split("## Dropped")[1]
    )
    body = md.split("## Dropped")[0]
    assert "rapid pace" not in body and "SOC 2 is named in 1 public" not in body
    assert "[E" in body  # citations are rendered as links


def test_service_falls_back_when_claude_output_is_unusable_or_mostly_unverified(seeded):
    populate(seeded)
    with session_scope(seeded) as s:
        vb, md = generate_brief(s, "acme.example", _llm("I cannot comply"))
    assert vb.brief.writer == "deterministic" and "failed" in vb.notes[0] and "## Notes" in md
    junk = {
        "claims": [{"text": "Everything is great.", "cites": ["E1"], "quote": None}],
        "talk_track": [],
    }
    with session_scope(seeded) as s:
        vb, _ = generate_brief(s, "acme.example", _llm(junk))
    assert vb.brief.writer == "deterministic" and "only 0 verified claims" in vb.notes[0]
    assert vb.verified == vb.total


def test_unknown_account_and_privacy_of_the_markdown(seeded):
    with session_scope(seeded) as s, pytest.raises(AccountNotFound):
        generate_brief(s, "nope.example")
    populate(seeded)
    with session_scope(seeded) as s:
        _, md = generate_brief(s, "acme.example")
    assert "Likely buying committee (inferred roles, not evidence; no individuals)" in md
    assert "@" not in md.replace("@@", "")  # no email addresses anywhere in a brief


def test_cli_and_api(settings, seeded, monkeypatch, tmp_path):
    populate(seeded)
    client = TestClient(create_app(settings, seeded))
    r = client.get("/accounts/acme.example/brief").json()
    assert r["claims_verified"] == r["claims_total"] >= 5 and "# Account brief" in r["markdown"]
    assert client.get("/accounts/missing.io/brief").status_code == 404

    monkeypatch.setenv("CSE_DATABASE_URL", settings.database_url)
    get_settings.cache_clear()
    runner = CliRunner()
    out = runner.invoke(cli_app, ["brief", "ACME.example", "--out", str(tmp_path / "b"), "--show"])
    assert out.exit_code == 0 and '"claims_verified"' in out.output
    assert (
        (tmp_path / "b" / "acme.example.md")
        .read_text(encoding="utf-8")
        .startswith("# Account brief")
    )
    assert runner.invoke(cli_app, ["brief", "missing.io", "--out", str(tmp_path)]).exit_code == 2
    monkeypatch.setenv("CSE_CLAUDE_CLI", "definitely-not-a-real-cli")
    get_settings.cache_clear()
    bad = runner.invoke(cli_app, ["brief", "acme.example", "--llm", "--out", str(tmp_path)])
    get_settings.cache_clear()
    assert bad.exit_code != 0 and "claude CLI not found" in bad.output


def test_brief_dataclass_helpers():
    b = Brief("a.io", claims=[Claim("x", ["E1"])])
    assert b.writer == "deterministic" and b.talk_track == []


def test_numbers_inside_a_quoted_title_are_not_checked_as_claims(seeded):
    populate(seeded)
    with session_scope(seeded) as s:
        acc = AccountRepo(s).get_by_domain("acme.example")
        assert acc is not None
        SignalRepo(s).add_new(
            acc.id, [SignalCandidate("security_hiring", POST, "Security Lead (100% Remote)")]
        )
        s.flush()
        inp, ev = build_scoring_input(s, acc), build_evidence(s, acc)
    idx = {e.id: e for e in ev}
    role = next(e for e in ev if e.label == "Security Lead (100% Remote)")
    ok = Claim("An open 'Security Lead (100% Remote)' role exists.", [role.id], "Security Lead")
    assert verify_claim(ok, idx, inp) == []
    fake = Claim("An open role pays 100% more.", [role.id])
    assert any("unverifiable %" in p for p in verify_claim(fake, idx, inp))


def test_closed_roles_never_become_brief_claims(seeded):
    inp, ev = ctx(seeded, history=True)
    with session_scope(seeded) as s:
        acc = AccountRepo(s).get_by_domain("acme.example")
        assert acc is not None
        SnapshotRepo(s).add_if_due(
            acc.id,
            State(T0, job_count=40, security_titles=()),
            0,
            now=T0 + timedelta(days=14),
        )
        ev = build_evidence(s, acc)
        inp = build_scoring_input(s, acc)
    assert any("no longer open" in e.snippet for e in ev)
    vb = verify_brief(DeterministicWriter().write(inp, ev), ev, inp)
    assert not any("no longer open" in v.claim.text for v in vb.claims) and not vb.dropped


def test_apostrophes_in_words_are_not_quotes_and_verbatim_quotes_are_allowed(seeded):
    inp, ev = ctx(seeded)
    idx = {e.id: e for e in ev}
    fw = next(e for e in ev if e.label == "ISO 27001")
    contraction = Claim(
        "You've said ISO 27001 matters and you'll need an owner.", [fw.id], "ISO 27001"
    )
    assert (
        verify_claim(contraction, idx, inp) == []
    )  # "'ve said ... you'" must not parse as a quote
    verbatim = Claim(
        "The posting asks to 'Lead our ISO 27001 programme' directly.", [fw.id], "ISO 27001"
    )
    assert verify_claim(verbatim, idx, inp) == []  # a verbatim phrase from the cited snippet
    invented = Claim("The posting says 'Lead our NIS2 programme' directly.", [fw.id], "ISO 27001")
    assert any("quoted" in p or "NIS2" in p for p in verify_claim(invented, idx, inp))


# --- reviewer-driven hardening ------------------------------------------------------------------
def test_numbers_must_match_what_they_count(seeded):
    inp, ev = ctx(seeded)
    idx = {e.id: e for e in ev}
    soc = next(e for e in ev if e.label == "SOC 2")
    board = next(e for e in ev if e.kind == "board")
    role = next(e for e in ev if e.kind == "security_role")
    # SOC 2 appears in 1 post; "40" is the job count and "2" the security-role count: neither fits
    assert any(
        "does not match its stored count" in p
        for p in verify_claim(
            Claim("SOC 2 is named in 40 public job posts.", [soc.id], "SOC 2"), idx, inp
        )
    )
    assert any(
        "security postings" in p
        for p in verify_claim(
            Claim("The company has 40 open security postings.", [role.id], "Head of GRC"), idx, inp
        )
    )
    assert any(
        "open roles" in p
        for p in verify_claim(
            Claim("The public job board lists 2 open roles.", [board.id], "open public roles"),
            idx,
            inp,
        )
    )
    assert (
        verify_claim(
            Claim("The public job board lists 40 open roles.", [board.id], "40 open"), idx, inp
        )
        == []
    )


def test_quote_must_be_related_and_not_trivial(seeded):
    inp, ev = ctx(seeded)
    idx = {e.id: e for e in ev}
    enr = next(e for e in ev if e.kind == "enrichment" and "not found" in e.snippet)
    ok = Claim("No public trust page was found.", [enr.id], "not found")
    assert verify_claim(ok, idx, inp) == []
    assert any(
        "not in the cited" in p
        for p in verify_claim(Claim("No public trust page was found.", [enr.id], "no"), idx, inp)
    )
    unrelated = Claim("No public trust page was found.", [enr.id], "trust page: not found")
    assert verify_claim(unrelated, idx, inp) == []  # shares words with the claim
    assert any(
        "unrelated" in p
        for p in verify_claim(Claim("The CFO approved budget.", [enr.id], "not found"), idx, inp)
    )


@pytest.mark.parametrize(
    "text",
    ["Not only a CISO but a DPO is being hired.", "No doubt a Compliance Officer joined."],
)
def test_not_only_and_no_doubt_are_not_negations(seeded, text):
    inp, ev = ctx(seeded)
    from cse.scoring.factcheck import check_reason

    c = check_reason(text, inp)
    assert not c.supported and not any(a.startswith("absent:") for a in c.anchors)


def test_pii_is_redacted_in_evidence_and_rejected_in_claims(seeded):
    populate(seeded)
    with session_scope(seeded) as s:
        acc = AccountRepo(s).get_by_domain("acme.example")
        assert acc is not None
        SignalRepo(s).add_new(
            acc.id,
            [
                SignalCandidate(
                    "framework_mention",
                    OTHER,
                    "NIS2 contact jane@acme.eu or +49 30 1234567",
                    "NIS2",
                )
            ],
        )
        s.flush()
        inp, ev = build_scoring_input(s, acc), build_evidence(s, acc)
    nis2 = next(e for e in ev if e.label == "NIS2")
    assert (
        "jane@acme.eu" not in nis2.snippet
        and "[email]" in nis2.snippet
        and "[phone]" in nis2.snippet
    )
    idx = {e.id: e for e in ev}
    leak = Claim("NIS2 is named in 1 public job post; mail jane@acme.eu.", [nis2.id], "NIS2")
    assert any("email address or phone" in p for p in verify_claim(leak, idx, inp))


def test_malformed_model_output_drops_one_claim_instead_of_crashing(seeded):
    inp, ev = ctx(seeded)
    brief = Brief("acme.example", claims=[Claim("x", ["E1"], quote=5)])  # type: ignore[arg-type]
    vb = verify_brief(brief, ev, inp)
    assert vb.verified == 0 and vb.dropped
    parsed = parse_brief("a.io", '{"claims":[{"text":"SOC 2","cites":["E1"],"quote":5}]}', "w")
    assert parsed.claims[0].quote is None


def test_rendering_neutralises_markdown_and_unsafe_links(seeded):
    from cse.brief.models import Evidence, Verdict, VerifiedBrief
    from cse.brief.render import render_markdown, safe_url

    assert safe_url("javascript:alert(1)") is None and safe_url("data:text/html,x") is None
    assert safe_url("https://a.io/x)y z") == "https://a.io/x%29y%20z"
    evil = Claim("x\n\n## Injected\n[click](javascript:alert(1)) `rm`", ["E1", "E2"], None)
    ev = [
        Evidence("E1", "framework", "SOC 2](javascript:x)", "snip", "javascript:alert(1)"),
        Evidence("E2", "framework", "ok", "snip", "https://a.io/p"),
    ]
    vb = VerifiedBrief(
        Brief("a.io", claims=[evil], writer="w"),
        ev,
        [Verdict(evil, ["bad `thing`\nnewline"]), Verdict(Claim("fine", ["E2"]), [])],
        [],
    )
    md = render_markdown(
        vb, name="A *b*", meta="m", score_line="s", next_action="n\n# h", roles=[("r", "p")]
    )
    outside_code = re.sub(r"`[^`]*`", "", md)  # code spans are inert
    assert not any(line.lstrip().startswith("## Injected") for line in md.splitlines())
    assert not re.search(r"(?<!\\)\]\(javascript:", outside_code) and "<javascript" not in md
    assert "[E2](https://a.io/p)" in md and "(no safe link)" in md
    dropped_line = next(line for line in md.splitlines() if "Injected" in line)
    assert dropped_line.startswith("- `") and "\n" not in dropped_line


def test_cli_rejects_path_like_domains(settings, factory, monkeypatch, tmp_path):
    monkeypatch.setenv("CSE_DATABASE_URL", settings.database_url)
    get_settings.cache_clear()
    for bad in ("..\\x", "a/b", "/etc/passwd", "a b"):
        r = CliRunner().invoke(cli_app, ["brief", bad, "--out", str(tmp_path)])
        assert r.exit_code != 0 and "plausible domain" in r.output
    get_settings.cache_clear()
    assert not list(tmp_path.glob("*.md"))


def test_quote_aliases_of_the_same_framework_are_related():
    from cse.brief.models import Evidence
    from cse.scoring import ScoringInput

    inp = ScoringInput(domain="a.io", name="A", framework_counts={"GDPR": 1, "SOC 2": 1})
    ev = [
        Evidence("E1", "framework", "GDPR", "Datenschutz nach DSGVO", "https://x/1"),
        Evidence("E2", "framework", "SOC 2", "audit SOC2 Type II", "https://x/2"),
    ]
    idx = {e.id: e for e in ev}
    gdpr = Claim("GDPR is named in 1 public job post.", ["E1"], "DSGVO")
    soc = Claim("SOC 2 is named in 1 public job post.", ["E2"], "SOC2")
    assert verify_claim(gdpr, idx, inp) == []  # DSGVO is GDPR's German name
    assert verify_claim(soc, idx, inp) == []  # SOC2 and SOC 2 match once spacing is ignored
    # a quote about a different framework than the claim is still rejected
    wrong = Claim("SOC 2 is named in 1 public job post.", ["E1"], "DSGVO")
    problems = verify_claim(wrong, idx, inp)
    assert any("names SOC 2 but no cited evidence" in p for p in problems)
    assert any("unrelated" in p for p in problems)
