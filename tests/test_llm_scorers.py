import json
import subprocess

import httpx
import pytest
import respx

from cse.config import Settings
from cse.scoring import (
    AnthropicAPIScorer,
    ClaudeCodeScorer,
    RulesScorer,
    ScorerChain,
    ScorerError,
    ScoringInput,
    build_chain,
)
from cse.scoring.llm import parse_result

GOOD = {
    "score": 82,
    "tier": "hot",
    "frameworks": ["SOC 2"],
    "reasons": ["hiring CISO"],
    "next_action": "Call",
}
INP = ScoringInput(domain="a.com", name="A", framework_counts={"SOC 2": 2})


def envelope(result: str, is_error: bool = False) -> str:
    return json.dumps({"type": "result", "is_error": is_error, "result": result})


def runner_returning(*outputs, returncode=0):
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        out = outputs[min(len(calls) - 1, len(outputs) - 1)]
        return subprocess.CompletedProcess(cmd, returncode, stdout=out, stderr="boom")

    run.calls = calls  # type: ignore[attr-defined]
    return run


def test_parse_handles_code_fence_and_prose():
    txt = "Sure!\n```json\n" + json.dumps(GOOD) + "\n```"
    assert parse_result(txt).score == 82


def test_parse_tier_is_derived_from_score():
    bad_tier = {**GOOD, "score": 20, "tier": "hot"}
    assert parse_result(json.dumps(bad_tier)).tier == "cold"


@pytest.mark.parametrize(
    "txt", ["no json", '{"score": 150, "tier": "hot"}', '{"score": 5}', "{broken"]
)
def test_parse_rejects_invalid(txt):
    with pytest.raises(ScorerError):
        parse_result(txt)


def test_claude_code_scorer_happy_path():
    r = runner_returning(envelope(json.dumps(GOOD)))
    res = ClaudeCodeScorer("claude", runner=r).score(INP)
    assert res.score == 82 and res.tier == "hot"
    cmd = r.calls[0]
    assert "-p" in cmd and "--output-format" in cmd and "json" in cmd


def test_claude_code_scorer_retries_once_on_bad_json():
    r = runner_returning(envelope("sorry, here is prose"), envelope(json.dumps(GOOD)))
    assert ClaudeCodeScorer(runner=r).score(INP).score == 82
    assert len(r.calls) == 2 and "ONLY the JSON" in r.calls[1][2]


def test_claude_code_scorer_gives_up_after_one_retry():
    r = runner_returning(envelope("nope"))
    with pytest.raises(ScorerError):
        ClaudeCodeScorer(runner=r).score(INP)
    assert len(r.calls) == 2


def test_claude_code_scorer_timeout_nonzero_and_error_envelope():
    def timeout(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 1)

    with pytest.raises(ScorerError):
        ClaudeCodeScorer(runner=timeout).score(INP)
    with pytest.raises(ScorerError):
        ClaudeCodeScorer(runner=runner_returning("", returncode=1)).score(INP)
    with pytest.raises(ScorerError):
        ClaudeCodeScorer(runner=runner_returning(envelope("rate limited", is_error=True))).score(
            INP
        )
    with pytest.raises(ScorerError):
        ClaudeCodeScorer(runner=runner_returning("not json at all")).score(INP)


@respx.mock
def test_anthropic_api_scorer_and_failure():
    route = respx.post("https://api.anthropic.com/v1/messages")
    route.side_effect = [
        httpx.Response(200, json={"content": [{"type": "text", "text": json.dumps(GOOD)}]}),
        httpx.Response(500),
        httpx.Response(500),
    ]
    s = AnthropicAPIScorer("k", "m")
    assert s.score(INP).score == 82
    assert route.calls[0].request.headers["x-api-key"] == "k"
    with pytest.raises(ScorerError):
        s.score(INP)


def test_chain_falls_back_to_next_scorer_and_records_name():
    class Failing:
        name = "failing"

        def score(self, inp):
            raise ScorerError("down")

    chain = ScorerChain([Failing(), RulesScorer()])
    res, used = chain.score(INP)
    assert used == "rules" and chain.failures == {"failing": 1}


def test_chain_prefers_claude_code_and_defaults_to_rules(monkeypatch):
    monkeypatch.setattr("cse.scoring.llm.shutil.which", lambda _: None)
    assert [s.name for s in build_chain(Settings(anthropic_api_key="")).scorers] == ["rules"]
    monkeypatch.setattr("cse.scoring.llm.shutil.which", lambda _: "/bin/claude")
    names = [s.name for s in build_chain(Settings(anthropic_api_key="k")).scorers]
    assert names == ["anthropic_api", "claude_code", "rules"]
    assert [s.name for s in build_chain(Settings(), use_llm=False).scorers] == ["rules"]
