"""CRM sync service: only accounts whose latest score changed since the last successful sync."""

from __future__ import annotations

import asyncio

from sqlalchemy.orm import Session

from cse.crm import CRM, CRMRecord
from cse.repositories import AccountRepo, CrmSyncRepo


def sync_crm(
    session: Session,
    crm: CRM,
    force: bool = False,
    limit: int | None = None,
    dry_run: bool = False,
) -> dict[str, int]:
    accounts, syncs = AccountRepo(session), CrmSyncRepo(session)
    latest = accounts.latest_scores()
    existing = syncs.for_target(crm.name)
    records: list[CRMRecord] = []
    score_ids: dict[int, int] = {}
    skipped = 0
    for acc in accounts.all():
        sc = latest.get(acc.id)
        if not sc:
            continue
        prev = existing.get(acc.id)
        if prev and prev.status == "synced" and prev.synced_score_id == sc.id and not force:
            skipped += 1
            continue
        score_ids[acc.id] = sc.id
        records.append(
            CRMRecord(
                account_id=acc.id,
                domain=acc.domain,
                name=acc.name,
                country=acc.country,
                industry=acc.industry,
                score=sc.score,
                tier=sc.tier,
                frameworks=list(sc.frameworks or []),
                next_action=sc.next_action,
                external_id=prev.external_id if prev else None,
            )
        )
    if limit is not None:
        records = records[:limit]
    if dry_run:
        return {"target": len(records), "dry_run": 1, "skipped_unchanged": skipped}
    outcomes = asyncio.run(crm.upsert(records)) if records else []
    counts = {
        "target": len(records),
        "synced": 0,
        "failed": 0,
        "skipped_unchanged": skipped,
        "created": 0,
        "updated": 0,
    }
    errors: list[str] = []
    for o in outcomes:
        syncs.record(
            o.account_id,
            crm.name,
            o.status,
            o.external_id,
            score_ids[o.account_id],
            o.error,
            existing=existing.get(o.account_id),
        )
        if o.status == "synced":
            counts["synced"] += 1
            counts[o.action] = counts.get(o.action, 0) + 1
        else:
            counts["failed"] += 1
            errors.append(f"account {o.account_id}: {o.error}")
    return counts
