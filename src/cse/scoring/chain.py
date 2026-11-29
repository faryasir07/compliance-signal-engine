"""Provider fallback chain: AnthropicAPI -> ClaudeCode -> Rules (always last, never fails)."""

from __future__ import annotations

from cse.config import Settings
from cse.logging import get_logger
from cse.scoring.base import Scorer, ScorerError, ScoreResult, ScoringInput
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

    def score(self, inp: ScoringInput) -> tuple[ScoreResult, str]:
        for s in self.scorers:
            try:
                return apply_trend_guard(s.score(inp), inp), s.name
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
