"""Scoring service: rules for everyone (cheap), LLM chain for the top-N; skips unchanged inputs."""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Sequence
from typing import Any

from sqlalchemy.orm import Session

from cse.changes import Delta
from cse.extraction import is_grc_role
from cse.logging import get_logger
from cse.models import Account, Signal
from cse.repositories import AccountRepo, ScoreRepo, SignalRepo, SnapshotRepo
from cse.scoring import RulesScorer, ScorerChain, ScorerError, ScoringInput
from cse.scoring.base import ChangeFacts

log = get_logger("score")


def change_facts(delta: Delta | None) -> ChangeFacts:
    if delta is None:
        return ChangeFacts()  # fewer than two snapshots: no trend information
    return ChangeFacts(
        history=True,
        window_days=round(delta.window_days, 2),
        open_roles_delta=delta.roles_delta if delta.roles_change_significant else 0,
        new_security_roles=list(delta.new_security_titles[:5]),
        new_frameworks=list(delta.new_frameworks),
        trust_page_appeared=delta.trust_page_appeared,
        security_txt_appeared=delta.security_txt_appeared,
    )


_UNSET: Any = object()


def build_scoring_input(
    session: Session,
    acc: Account,
    signals: Sequence[Signal] | None = None,
    delta: Any = _UNSET,
) -> ScoringInput:
    """`signals` / `delta` may be preloaded in bulk by the caller to avoid per-account queries."""
    if signals is None:
        signals = SignalRepo(session).for_account(acc.id)
    if delta is _UNSET:
        delta = SnapshotRepo(session).delta(acc.id)
    fw = Counter(s.framework for s in signals if s.type == "framework_mention" and s.framework)
    titles = sorted({s.snippet or "" for s in signals if s.type == "security_hiring"})
    sec_urls = {s.evidence_url for s in signals if s.type == "security_hiring"}
    in_sec = sorted(
        {
            s.framework
            for s in signals
            if s.type == "framework_mention" and s.framework and s.evidence_url in sec_urls
        }
    )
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
        frameworks_in_security_roles=in_sec,
        grc_roles=[x for x in titles if is_grc_role(x)][:10],
        security_role_count=sum(1 for s in signals if s.type == "security_hiring"),
        enterprise_mentions=sum(1 for s in signals if s.type == "enterprise_language"),
        change=change_facts(delta),
    )


def score_accounts(
    session: Session,
    chain: ScorerChain | None = None,
    llm_top_n: int = 0,
    force: bool = False,
    llm_extra_domains: frozenset[str] = frozenset(),
) -> dict[str, int]:
    accounts, scores = AccountRepo(session), ScoreRepo(session)
    rules = RulesScorer()
    rules_ver = rules.version
    counts = {"scored": 0, "skipped_unchanged": 0, "llm_scored": 0, "llm_fallback": 0}
    inputs: dict[int, ScoringInput] = {}
    collected = [a for a in accounts.all() if a.last_collected_at is not None]
    ids = [a.id for a in collected]
    # bulk loads: a handful of queries in total instead of several per account
    all_signals = SignalRepo(session).for_accounts(ids)
    all_deltas = SnapshotRepo(session).deltas(ids)
    latest_rows = accounts.latest_scores()
    for acc in collected:
        inp = build_scoring_input(session, acc, all_signals[acc.id], all_deltas[acc.id])
        inputs[acc.id] = inp
        h = inp.input_hash()
        rules_hash = hashlib.sha256(f"{h}:{rules_ver}".encode()).hexdigest()  # 64 chars
        last = latest_rows.get(acc.id)
        # A rules row is valid only for the same inputs AND the same weights (rules_version), so
        # retuning refreshes them; a valid LLM row only depends on the inputs and is never shadowed.
        if last and not force:
            valid = (
                last.input_hash == rules_hash if last.scorer == "rules" else last.input_hash == h
            )
            if valid:
                counts["skipped_unchanged"] += 1
                continue
        scores.add(acc.id, rules.score(inp), "rules", rules_hash)
        counts["scored"] += 1

    if chain and (llm_top_n > 0 or llm_extra_domains):
        # Rank candidates by the deterministic score so the LLM set is stable across runs
        # (ranking by "latest score" would mix scorers and let the set drift beyond top-N).
        latest = accounts.latest_scores()
        live = {i: rules.score(inp).score for i, inp in inputs.items()}  # not the stored rows
        ranked = sorted(inputs, key=lambda i: (-live[i], i))
        top = ranked[:llm_top_n]
        extra = [i for i in ranked if inputs[i].domain in llm_extra_domains and i not in top]
        for acc_id in top + extra:
            inp = inputs[acc_id]
            current = latest[acc_id]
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
            scores.add(acc_id, res, used, inp.input_hash())
            counts["llm_scored"] += 1
    if chain:
        counts["llm_reasons_checked"] = chain.stats["reasons_checked"]
        counts["llm_reasons_unsupported"] = chain.stats["reasons_unsupported"]
    session.flush()
    return counts
