"""HubSpot CRM v3 client for company objects.

Idempotency: a known external_id => batch update; otherwise search by domain => update if found,
create if not. Re-running never duplicates companies. 429s are retried (Retry-After honoured).
"""

from __future__ import annotations

from typing import Any

from cse.crm.base import CRMRecord, SyncOutcome
from cse.http import FetchError, PoliteClient
from cse.logging import get_logger

log = get_logger("hubspot")
BASE = "https://api.hubapi.com"
BATCH = 100

CUSTOM_PROPERTIES: list[dict[str, Any]] = [
    {"name": "cse_score", "label": "CSE Score", "type": "number", "fieldType": "number"},
    {"name": "cse_tier", "label": "CSE Tier", "type": "string", "fieldType": "text"},
    {"name": "cse_frameworks", "label": "CSE Frameworks", "type": "string", "fieldType": "text"},
    {
        "name": "cse_next_action",
        "label": "CSE Next Action",
        "type": "string",
        "fieldType": "textarea",
    },
]


def to_properties(r: CRMRecord) -> dict[str, str]:
    props = {
        "name": r.name,
        "domain": r.domain,
        "cse_score": str(r.score),
        "cse_tier": r.tier,
        "cse_frameworks": ", ".join(r.frameworks),
        "cse_next_action": r.next_action,
    }
    if r.country:
        props["country"] = r.country
    return props


def _chunks(items: list[Any], n: int) -> list[list[Any]]:
    return [items[i : i + n] for i in range(0, len(items), n)]


class HubSpotCRM:
    name = "hubspot"

    def __init__(self, token: str, user_agent: str, client: PoliteClient | None = None) -> None:
        self.client = client or PoliteClient(
            user_agent,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            min_interval=0.12,
            concurrency_per_host=2,
            max_retries=5,
        )
        self._props_ready = False

    async def check(self) -> dict[str, object]:
        """Read-only probes (no writes): company read access and the cse_* properties."""
        out: dict[str, object] = {}
        try:
            r = await self.client.get(f"{BASE}/crm/v3/objects/companies?limit=1")
            out["read_companies"] = r.status_code
        except FetchError as e:
            out["read_companies"] = e.status or e.kind
        for prop in CUSTOM_PROPERTIES:
            key = f"property_{prop['name']}"
            try:
                r = await self.client.get(f"{BASE}/crm/v3/properties/companies/{prop['name']}")
                out[key] = {200: "exists", 404: "missing"}.get(r.status_code, r.status_code)
            except FetchError as e:
                out[key] = "missing" if e.status == 404 else (e.status or e.kind)
        return out

    async def ensure_properties(self) -> None:
        if self._props_ready:
            return
        for prop in CUSTOM_PROPERTIES:
            body = {**prop, "groupName": "companyinformation"}
            resp = await self.client.request(
                "POST", f"{BASE}/crm/v3/properties/companies", json=body
            )
            if resp.status_code not in (200, 201, 409):
                log.warning("hubspot_property_failed", prop=prop["name"], status=resp.status_code)
        self._props_ready = True

    async def _find_by_domain(self, domain: str) -> str | None:
        body = {
            "filterGroups": [
                {"filters": [{"propertyName": "domain", "operator": "EQ", "value": domain}]}
            ],
            "properties": ["domain"],
            "limit": 1,
        }
        resp = await self.client.request(
            "POST", f"{BASE}/crm/v3/objects/companies/search", json=body
        )
        if resp.status_code != 200:
            raise FetchError(str(resp.url), "http_status", resp.status_code)
        results = resp.json().get("results", [])
        return str(results[0]["id"]) if results else None

    async def upsert(self, records: list[CRMRecord]) -> list[SyncOutcome]:
        await self.ensure_properties()
        outcomes: dict[int, SyncOutcome] = {}
        to_update: list[tuple[CRMRecord, str]] = []
        to_create: list[CRMRecord] = []
        for r in records:
            try:
                ext = r.external_id or await self._find_by_domain(r.domain)
            except FetchError as e:
                outcomes[r.account_id] = SyncOutcome(r.account_id, "failed", error=str(e))
                continue
            (to_update.append((r, ext)) if ext else to_create.append(r))

        for chunk in _chunks(to_update, BATCH):
            body = {"inputs": [{"id": ext, "properties": to_properties(r)} for r, ext in chunk]}
            resp = await self.client.request(
                "POST", f"{BASE}/crm/v3/objects/companies/batch/update", json=body
            )
            ok = resp.status_code in (200, 201, 202)
            for r, ext in chunk:
                outcomes[r.account_id] = (
                    SyncOutcome(r.account_id, "synced", "updated", ext)
                    if ok
                    else SyncOutcome(
                        r.account_id, "failed", error=f"batch update {resp.status_code}"
                    )
                )

        for chunk in _chunks(to_create, BATCH):
            body = {"inputs": [{"properties": to_properties(r)} for r in chunk]}
            resp = await self.client.request(
                "POST", f"{BASE}/crm/v3/objects/companies/batch/create", json=body
            )
            if resp.status_code in (200, 201, 202):
                by_domain = {
                    (x.get("properties") or {}).get("domain"): str(x["id"])
                    for x in resp.json().get("results", [])
                }
                for r in chunk:
                    ext = by_domain.get(r.domain)
                    outcomes[r.account_id] = (
                        SyncOutcome(r.account_id, "synced", "created", ext)
                        if ext
                        else SyncOutcome(
                            r.account_id, "failed", error="created but id not returned"
                        )
                    )
            else:
                for r in chunk:
                    outcomes[r.account_id] = SyncOutcome(
                        r.account_id, "failed", error=f"batch create {resp.status_code}"
                    )
        return [outcomes[r.account_id] for r in records]
