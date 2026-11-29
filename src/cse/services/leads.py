"""Inbound lead handling: sanitise, match to an account, score, route by region.

Privacy by design: the payload model has NO name/email fields. Unknown fields are dropped, and
emails/phone numbers are redacted from free text before anything is persisted.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy.orm import Session

from cse.dedup import normalize_domain
from cse.extraction import FRAMEWORK_PATTERNS, is_security_role
from cse.repositories import AccountRepo, LeadRepo, ScoreRepo
from cse.scoring.base import tier_for

EMAIL = re.compile(r"[\w.+\-]+@[\w\-]+(?:\.[\w\-]+)+")
PHONE = re.compile(r"(?<!\w)\+?\d[\d\s().\-]{7,}\d")

REGIONS: dict[str, set[str]] = {
    "dach": {"DE", "AT", "CH", "LI"},
    "nordics": {"SE", "NO", "DK", "FI", "IS"},
    "uki": {"GB", "IE"},
    "benelux-fr": {"FR", "BE", "NL", "LU"},
    "south": {"ES", "PT", "IT", "GR", "MT", "CY"},
    "cee": {"PL", "CZ", "SK", "HU", "RO", "BG", "HR", "SI", "EE", "LV", "LT", "RS"},
}


def redact(text: str) -> str:
    return PHONE.sub("[phone]", EMAIL.sub("[email]", text))


def region_for(country: str | None) -> str:
    c = (country or "").upper()
    return next((r for r, cs in REGIONS.items() if c in cs), "global")


class InboundLeadIn(BaseModel):
    model_config = ConfigDict(extra="ignore")  # unknown (possibly personal) fields are dropped

    company_name: str | None = Field(default=None, max_length=255)
    company_domain: str | None = Field(default=None, max_length=255)
    country: str | None = Field(default=None, min_length=2, max_length=2)
    employee_count: int | None = Field(default=None, ge=1, le=1_000_000)
    role: str | None = Field(default=None, max_length=128)  # job title only
    message: str | None = Field(default=None, max_length=2000)
    source: str = Field(default="website", max_length=64)

    @field_validator("country")
    @classmethod
    def _upper(cls, v: str | None) -> str | None:
        return v.upper() if v else v

    @field_validator("message", "role", "company_name")
    @classmethod
    def _redact(cls, v: str | None) -> str | None:
        return redact(v) if v else v

    @model_validator(mode="after")
    def _need_company(self) -> InboundLeadIn:
        if not (self.company_name or self.company_domain):
            raise ValueError("company_name or company_domain is required")
        return self


@dataclass
class LeadDecision:
    lead_id: int
    matched_domain: str | None
    score: int
    tier: str
    routed_to: str
    priority: str
    sla_hours: int
    reasons: list[str] = field(default_factory=list)


def process_lead(session: Session, lead: InboundLeadIn) -> LeadDecision:
    accounts, scores = AccountRepo(session), ScoreRepo(session)
    acc = accounts.get_by_domain(lead.company_domain) if lead.company_domain else None
    reasons: list[str] = []
    base = 0
    if acc:
        latest = scores.latest(acc.id)
        if latest:
            base = round(latest.score * 0.6)
            reasons.append(f"+{base} known account ({acc.name}) with outbound score {latest.score}")
        else:
            reasons.append(f"known account ({acc.name}) but not yet scored")
    else:
        reasons.append("no matching account in the signal database")
    intent = 15
    reasons.append("+15 inbound intent (requested contact)")
    fws = [fw for fw, pat in FRAMEWORK_PATTERNS.items() if pat.search(lead.message or "")]
    if fws:
        pts = min(30, 10 * len(fws))
        intent += pts
        reasons.append(f"+{pts} message mentions {', '.join(fws)}")
    if lead.role and is_security_role(lead.role):
        intent += 10
        reasons.append("+10 security/compliance role")
    if lead.employee_count and 20 <= lead.employee_count <= 1000:
        intent += 10
        reasons.append("+10 employee count in target band (20-1000)")
    score = min(100, base + intent)
    tier = tier_for(score)
    country = lead.country or (acc.country if acc else None)
    region = region_for(country)
    team = f"ae-{region}" if tier == "hot" else f"sdr-{region}"
    priority, sla = ("P1", 1) if tier == "hot" else ("P2", 8) if tier == "warm" else ("P3", 48)
    payload = lead.model_dump()
    row = LeadRepo(session).add(payload, acc.id if acc else None, score, team)
    return LeadDecision(
        row.id, acc.domain if acc else None, score, tier, team, priority, sla, reasons
    )


def domain_of(lead: InboundLeadIn) -> str | None:
    return normalize_domain(lead.company_domain) if lead.company_domain else None
