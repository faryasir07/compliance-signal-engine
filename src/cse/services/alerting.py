"""Build alert reports ("why call today") and dispatch to sinks; failure alerts for bad runs."""

from __future__ import annotations

import asyncio
from collections import Counter

from sqlalchemy.orm import Session

from cse.alerts import AlertItem, AlertReport, AlertSink
from cse.logging import get_logger
from cse.models import Run
from cse.repositories import AccountRepo, SignalRepo

log = get_logger("alerting")


def build_report(session: Session, run_id: int | None, top_n: int = 15) -> AlertReport:
    accounts, signals = AccountRepo(session), SignalRepo(session)
    latest = accounts.latest_scores()
    totals = Counter(sc.tier for sc in latest.values())
    by_id = {a.id: a for a in accounts.all()}
    hot = sorted((s for s in latest.values() if s.tier == "hot"), key=lambda s: -s.score)[:top_n]
    items: list[AlertItem] = []
    for sc in hot:
        acc = by_id[sc.account_id]
        sigs = signals.for_account(acc.id)
        order = {"framework_mention": 0, "security_hiring": 1, "enterprise_language": 2}
        evid = [
            (
                f'{s.framework or s.type.replace("_", " ")}: "{(s.snippet or "")[:110]}"',
                s.evidence_url or "",
            )
            for s in sorted(sigs, key=lambda s: order.get(s.type, 9))
            if s.evidence_url and s.type in order
        ]
        items.append(
            AlertItem(
                domain=acc.domain,
                name=acc.name,
                country=acc.country,
                industry=acc.industry,
                score=sc.score,
                tier=sc.tier,
                frameworks=list(sc.frameworks or []),
                reasons=list(sc.reasons or []),
                next_action=sc.next_action,
                evidence=evid[:3],
                scorer=sc.scorer,
            )
        )
    return AlertReport(
        run_id=run_id,
        items=items,
        totals={
            "accounts": len(latest),
            "hot": totals["hot"],
            "warm": totals["warm"],
            "cold": totals["cold"],
        },
    )


def send_report(report: AlertReport, sinks: list[AlertSink]) -> list[str]:
    async def _go() -> list[str]:
        out: list[str] = []
        for s in sinks:
            try:
                dest = await s.send_report(report)
                out.append(f"{s.name}:{dest}")
            except Exception as e:  # one broken sink must not block the others
                log.error("alert_sink_failed", sink=s.name, error=str(e))
        return out

    return asyncio.run(_go())


def failure_reason(run: Run, error_rate_threshold: float) -> str | None:
    counts = run.counts or {}
    if run.status == "failed":
        return f"run #{run.id} failed: {(run.errors or ['unknown error'])[0]}"
    attempted = counts.get("collected", 0) + counts.get("failed", 0)
    if attempted and counts.get("failed", 0) / attempted >= error_rate_threshold:
        return (
            f"run #{run.id} high collection error rate: {counts['failed']}/{attempted} "
            f"accounts failed"
        )
    return None


def alert_on_failure(run: Run, sinks: list[AlertSink], threshold: float) -> bool:
    reason = failure_reason(run, threshold)
    if not reason:
        return False
    details = "\n".join((run.errors or [])[:10]) or "see run logs"

    async def _go() -> None:
        for s in sinks:
            try:
                await s.send_failure(f"cse alert: {reason}", details)
            except Exception as e:
                log.error("failure_alert_sink_failed", sink=s.name, error=str(e))

    asyncio.run(_go())
    return True
