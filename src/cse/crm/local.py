"""Default CRM: Postgres is the system of record; ids are stable and derived from account ids."""

from __future__ import annotations

from cse.crm.base import CRMRecord, SyncOutcome


class LocalCRM:
    name = "local"

    async def upsert(self, records: list[CRMRecord]) -> list[SyncOutcome]:
        return [
            SyncOutcome(
                r.account_id,
                "synced",
                "updated" if r.external_id else "created",
                r.external_id or f"local-{r.account_id}",
            )
            for r in records
        ]
