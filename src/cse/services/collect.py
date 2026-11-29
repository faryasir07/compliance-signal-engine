"""Collection: fetch job boards + public trust pages concurrently; failures isolated per account."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy.orm import Session

from cse.adapters import get_adapter
from cse.changes import State
from cse.committee import infer_committee
from cse.enrichment import Enrichment, enrich_domain
from cse.extraction import SignalCandidate, extract_signals, is_security_role
from cse.http import FetchError, PoliteClient
from cse.logging import get_logger
from cse.repositories import AccountRepo, ContactRepo, SignalRepo, SnapshotRepo

log = get_logger("collect")


@dataclass
class Target:
    account_id: int
    domain: str
    ats: str
    token: str


@dataclass
class CollectResult:
    target: Target
    board_url: str = ""
    job_count: int = 0
    signals: list[SignalCandidate] = field(default_factory=list)
    security_titles: int = 0
    enrichment: Enrichment | None = None
    error: str | None = None


async def collect_one(client: PoliteClient, t: Target, enrich: bool) -> CollectResult:
    res = CollectResult(t)
    try:
        adapter = get_adapter(t.ats)
        res.board_url = adapter.board_url(t.token)
        posts = await adapter.fetch(client, t.token)
        res.job_count = len(posts)
        res.signals = extract_signals(posts, board_url=res.board_url)
        res.security_titles = sum(1 for p in posts if is_security_role(p.title))
    except (FetchError, ValueError) as e:
        res.error = f"{t.domain}: {e}"
        log.warning("collect_failed", domain=t.domain, error=str(e))
        return res
    except Exception as e:  # isolate unexpected parser bugs per account
        res.error = f"{t.domain}: unexpected {type(e).__name__}: {e}"
        log.error("collect_unexpected", domain=t.domain, error=str(e))
        return res
    if enrich:
        try:
            res.enrichment = await enrich_domain(client, t.domain)
        except Exception as e:  # enrichment is best-effort
            log.warning("enrich_failed", domain=t.domain, error=str(e))
    return res


async def collect_all(
    client: PoliteClient, targets: list[Target], enrich: bool, concurrency: int
) -> list[CollectResult]:
    sem = asyncio.Semaphore(concurrency)

    async def bounded(t: Target) -> CollectResult:
        async with sem:
            return await collect_one(client, t, enrich)

    return list(await asyncio.gather(*(bounded(t) for t in targets)))


def snapshot_state(r: CollectResult, acc_txt: bool | None, acc_trust: bool | None) -> State:
    fw: dict[str, int] = {}
    for s in r.signals:
        if s.type == "framework_mention" and s.framework:
            fw[s.framework] = fw.get(s.framework, 0) + 1
    titles = sorted({s.snippet for s in r.signals if s.type == "security_hiring"})
    return State(
        taken_at=datetime.now(UTC),
        job_count=r.job_count,
        security_titles=tuple(titles),
        framework_counts=fw,
        enterprise_mentions=sum(1 for s in r.signals if s.type == "enterprise_language"),
        has_security_txt=acc_txt,
        has_trust_page=acc_trust,
    )


def persist(
    session: Session, results: list[CollectResult], snapshot_min_interval: float = 3600.0
) -> dict[str, int]:
    accounts, signals, contacts = AccountRepo(session), SignalRepo(session), ContactRepo(session)
    snapshots = SnapshotRepo(session)
    by_id = {a.id: a for a in accounts.all()}
    counts = {
        "collected": 0,
        "failed": 0,
        "new_signals": 0,
        "jobs": 0,
        "snapshots": 0,
        "stale_signals_removed": 0,
    }
    for r in results:
        if r.error:
            counts["failed"] += 1
            continue
        acc = by_id[r.target.account_id]
        prev_jobs = acc.job_count or 0
        acc.job_count, acc.source_url = r.job_count, r.board_url
        acc.last_collected_at = datetime.now(UTC)
        if r.enrichment:
            acc.has_security_txt = r.enrichment.has_security_txt
            acc.has_trust_page = r.enrichment.has_trust_page
        if r.job_count == 0 and prev_jobs > 0:
            # an empty board right after a populated one is more likely a transient/shape glitch
            # than every job closing at once: keep the stored signals, prune on the next run
            added, removed = signals.add_new(acc.id, r.signals), 0
            log.warning("empty_board_prune_skipped", domain=acc.domain, previous_jobs=prev_jobs)
        else:
            added, removed = signals.replace_current(acc.id, r.signals)
        counts["new_signals"] += added
        counts["stale_signals_removed"] += removed
        state = snapshot_state(r, acc.has_security_txt, acc.has_trust_page)
        counts["snapshots"] += int(snapshots.add_if_due(acc.id, state, snapshot_min_interval))
        frameworks = {s.framework for s in r.signals if s.framework}
        contacts.upsert_roles(
            acc.id,
            infer_committee(
                acc.industry, [f for f in frameworks if f], r.security_titles > 0, r.job_count
            ),
        )
        counts["collected"] += 1
        counts["jobs"] += r.job_count
    session.flush()
    return counts


def collect(
    session: Session,
    client_factory: Callable[[], PoliteClient],
    *,
    limit: int | None = None,
    enrich: bool = True,
    concurrency: int = 8,
    snapshot_min_interval: float = 3600.0,
) -> tuple[dict[str, int], list[str]]:
    accts = [a for a in AccountRepo(session).all() if a.ats and a.board_token]
    if limit:
        accts = accts[:limit]
    targets = [Target(a.id, a.domain, a.ats or "", a.board_token or "") for a in accts]

    async def _run() -> tuple[list[CollectResult], dict[str, int]]:
        async with client_factory() as client:
            results = await collect_all(client, targets, enrich, concurrency)
            return results, dict(client.stats)

    results, http_stats = asyncio.run(_run())
    counts = persist(session, results, snapshot_min_interval)
    counts.update({f"http_{k}": v for k, v in http_stats.items()})
    return counts, [r.error for r in results if r.error]
