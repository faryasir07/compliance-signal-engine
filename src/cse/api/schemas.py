from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict


class ORM(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class ScoreOut(ORM):
    score: int
    tier: str
    frameworks: list[str]
    reasons: list[str]
    next_action: str
    scorer: str
    created_at: datetime


class AccountOut(ORM):
    domain: str
    name: str
    country: str | None
    industry: str | None
    ats: str | None
    job_count: int
    has_security_txt: bool | None
    has_trust_page: bool | None
    last_collected_at: datetime | None
    score: ScoreOut | None = None


class SignalOut(ORM):
    type: str
    framework: str | None
    evidence_url: str | None
    snippet: str | None
    detected_at: datetime


class ContactOut(ORM):
    role: str
    persona: str


class AccountDetail(AccountOut):
    signals: list[SignalOut] = []
    roles: list[ContactOut] = []


class AccountPage(BaseModel):
    items: list[AccountOut]
    total: int
    limit: int
    offset: int


class RunOut(ORM):
    id: int
    kind: str
    status: str
    started_at: datetime
    finished_at: datetime | None
    counts: dict[str, Any]
    errors: list[str]


class RunStarted(BaseModel):
    run_id: int
    status: str = "running"


class LeadDecisionOut(BaseModel):
    lead_id: int
    matched_account: str | None
    score: int
    tier: str
    routed_to: str
    priority: str
    sla_hours: int
    reasons: list[str]
