"""Output guards: no scorer may claim a trend the data cannot support."""

from __future__ import annotations

import re

from cse.scoring.base import ScorerError, ScoreResult, ScoringInput

# Words that assert change over time. A single snapshot is a level, never a rate.
TREND = re.compile(
    r"\b(velocity|accelerat\w*|surg(?:e|es|ed|ing)|momentum|ramp(?:ing|s)?[- ]up|"
    r"rapid(?:ly)?[- ](?:growth|growing|scal\w+|expan\w+|hiring)|hiring spree|growth rate|"
    r"hyper-?growth|fast[- ]growing|scaling (?:fast|quickly|up)|expanding (?:fast|quickly)|"
    r"ramped[- ]up|rising demand|growing (?:security|compliance|hiring|team)|"
    r"increasing(?:ly)?|doubl(?:e|ed|es|ing)|spik(?:e|es|ed|ing)|grew|grown|growth in)\b",
    re.I,
)


def mentions_trend(text: str) -> bool:
    return bool(TREND.search(text))


def strip_trend_reasons(reasons: list[str], history: bool) -> list[str]:
    """Drop trend claims unless the account has two snapshots."""
    return list(reasons) if history else [r for r in reasons if not mentions_trend(r)]


def apply_trend_guard(res: ScoreResult, inp: ScoringInput) -> ScoreResult:
    """Return `res` without unsupported trend language, or raise so the chain falls back."""
    if inp.change.history:
        return res
    reasons = strip_trend_reasons(res.reasons, False)
    if not reasons:
        raise ScorerError("every reason made an unsupported trend claim (no second snapshot)")
    action = res.next_action
    if mentions_trend(action):
        from cse.scoring.rules import next_action  # local import: rules imports base only

        action = next_action(res.tier, res.frameworks, bool(inp.security_hiring_titles))
    return res.model_copy(update={"reasons": reasons, "next_action": action})
