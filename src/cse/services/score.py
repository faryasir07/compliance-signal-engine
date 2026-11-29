"""Scoring service: rules for everyone (cheap), LLM chain for the top-N; skips unchanged inputs."""

from __future__ import annotations

from collections import Counter

from sqlalchemy.orm import Session

from cse.logging import get_logger
from cse.models import Account
from cse.repositories import AccountRepo, ScoreRepo, SignalRepo
from cse.scoring import RulesScorer, ScorerChain, ScorerError, ScoringInput

log = get_logger("score")


def build_scoring_input(session: Session, acc: Account) -> ScoringInput:
    signals = SignalRepo(session).for_account(acc.id)
    fw = Counter(s.framework for s in signals if s.type == "framework_mention" and s.framework)
    titles = sorted({s.snippet or "" for s in signals if s.type == "security_hiring"})
    return ScoringInput(
        domain=acc.domain,
        name=acc.name,
        country=acc.country,
        industry=acc.industry,
        job_count=acc.job_count or 0,
        has_security_txt=acc.has_security_txt,
        has_trust_page=acc.has_trust_page,
        framework_counts=dict(fw),
        security_hiring_titles=titles[:10],
        enterprise_mentions=sum(1 for s in signals if s.type == "enterprise_language"),
        velocity=(acc.job_count or 0) // 10 * 10,
    )


def score_accounts(
    session: Session, chain: ScorerChain | None = None, llm_top_n: int = 0, force: bool = False
) -> dict[str, int]:
    accounts, scores = AccountRepo(session), ScoreRepo(session)
    rules = RulesScorer()
    counts = {"scored": 0, "skipped_unchanged": 0, "llm_scored": 0, "llm_fallback": 0}
    inputs: dict[int, ScoringInput] = {}
    for acc in accounts.all():
        if acc.last_collected_at is None:
            continue
        inp = build_scoring_input(session, acc)
        inputs[acc.id] = inp
        h = inp.input_hash()
        last = scores.latest(acc.id)
        if last and last.input_hash == h and not force:
            counts["skipped_unchanged"] += 1
            continue
        scores.add(acc.id, rules.score(inp), "rules", h)
        counts["scored"] += 1

    if chain and llm_top_n > 0:
        # Rank candidates by the deterministic score so the LLM set is stable across runs
        # (ranking by "latest score" would mix scorers and let the set drift beyond top-N).
        latest = accounts.latest_scores()
        ranked = sorted(accounts.latest_scores("rules").values(), key=lambda s: -s.score)
        for sc in [s for s in ranked if s.account_id in inputs][:llm_top_n]:
            inp = inputs[sc.account_id]
            current = latest[sc.account_id]
            if current.scorer != "rules" and current.input_hash == inp.input_hash() and not force:
                continue
            try:
                res, used = chain.score(inp)
            except ScorerError:
                counts["llm_fallback"] += 1
                continue
            if used == "rules":
                counts["llm_fallback"] += 1
                continue
            scores.add(sc.account_id, res, used, inp.input_hash())
            counts["llm_scored"] += 1
    session.flush()
    return counts
