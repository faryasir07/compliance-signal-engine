"""CRM abstraction. The pipeline talks to this interface; HubSpot is just one implementation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol


@dataclass
class CRMRecord:
    account_id: int
    domain: str
    name: str
    country: str | None
    industry: str | None
    score: int
    tier: str
    frameworks: list[str] = field(default_factory=list)
    next_action: str = ""
    external_id: str | None = None  # known CRM id from a previous sync => update, no search


@dataclass
class SyncOutcome:
    account_id: int
    status: str  # synced | failed
    action: str = ""  # created | updated
    external_id: str | None = None
    error: str | None = None


class CRM(Protocol):
    name: str

    async def upsert(self, records: list[CRMRecord]) -> list[SyncOutcome]: ...
