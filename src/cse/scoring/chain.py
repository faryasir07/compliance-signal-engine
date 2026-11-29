"""Provider fallback chain: AnthropicAPI -> ClaudeCode -> Rules (always last, never fails)."""

from __future__ import annotations

from cse.config import Settings
from cse.logging import get_logger
from cse.scoring.base import Scorer, ScorerError, ScoreResult, ScoringInput
from cse.scoring.factcheck import filter_supported
from cse.scoring.guards import apply_trend_guard
from cse.scoring.llm import AnthropicAPIScorer, ClaudeCodeScorer
from cse.scoring.rules import RulesScorer

log = get_logger("scoring")


class ScorerChain:
    def __init__(self, scorers: list[Scorer]) -> None:
        if not scorers:
            raise ValueError("chain needs at least one scorer")
        self.scorers = scorers
        self.failures: dict[str, int] = {}
        # fact-check bookkeeping for LLM providers (rules are correct by construction)
        self.stats = {"reasons_checked": 0, "reasons_unsupported": 0}

    def score(self, inp: ScoringInput) -> tuple[ScoreResult, str]:
        for s in self.scorers:
            try:
                res = apply_trend_guard(s.score(inp), inp)
                if s.name != "rules":
                    self.stats["reasons_checked"] += len(res.reasons)
                    try:
                        res, dropped = filter_supported(res, inp)
                    except ValueError as e:
                        self.stats["reasons_unsupported"] += len(res.reasons)
                        raise ScorerError(str(e)) from e
                    self.stats["reasons_unsupported"] += dropped
                    if dropped:
                        log.warning(
                            "unsupported_reasons_dropped",
                            scorer=s.name,
                            domain=inp.domain,
                            n=dropped,
                        )
                return res, s.name
            except ScorerError as e:
                self.failures[s.name] = self.failures.get(s.name, 0) + 1
                log.warning(
                    "scorer_failed_fallback", scorer=s.name, domain=inp.domain, error=str(e)
                )
        raise ScorerError("all scorers failed")


def build_chain(settings: Settings, use_llm: bool = True) -> ScorerChain:
    chain: list[Scorer] = []
    if use_llm and settings.scorer_mode != "rules":
        if settings.anthropic_api_key:
            chain.append(AnthropicAPIScorer(settings.anthropic_api_key, settings.anthropic_model))
        cc = ClaudeCodeScorer(settings.claude_cli, settings.claude_timeout)
        if cc.available():
            chain.append(cc)
    chain.append(RulesScorer())
    return ScorerChain(chain)
