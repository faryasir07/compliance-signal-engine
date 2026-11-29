"""Role-based buying-committee inference. Roles only — never personal names or emails."""

from __future__ import annotations

from collections.abc import Iterable

REGULATED = {"fintech", "healthtech"}


def infer_committee(
    industry: str | None,
    frameworks: Iterable[str],
    has_security_hiring: bool,
    job_count: int,
) -> list[tuple[str, str]]:
    """Return (role, persona) pairs."""
    fw = set(frameworks)
    roles: list[tuple[str, str]] = [("CTO / VP Engineering", "technical_evaluator")]
    if has_security_hiring:
        roles.append(("Head of Security / CISO", "champion"))
    else:
        roles.append(("Head of Engineering (security owner)", "champion"))
    roles.append(("Head of Compliance / GRC", "champion"))
    if "GDPR" in fw or (industry or "").lower() in REGULATED:
        roles.append(("Data Protection Officer", "legal_compliance"))
    if job_count >= 100:
        roles.append(("CFO / Head of Finance", "economic_buyer"))
    else:
        roles.append(("CEO / Managing Director", "economic_buyer"))
    if fw & {"SOC 2", "ISO 27001", "TISAX"}:
        roles.append(("Head of Sales / RevOps (enterprise deals)", "business_sponsor"))
    return roles
