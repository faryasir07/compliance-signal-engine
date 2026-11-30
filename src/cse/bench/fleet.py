"""Deterministic synthetic fleet of companies and job boards for scale testing.

Nothing here touches the network. Boards are generated from (seed, token, version) so the same fleet
always produces the same signals, and bumping a token's version simulates a changed board.
"""

from __future__ import annotations

import hashlib
import random
from dataclasses import dataclass

from cse.dedup import Company

COUNTRIES = [
    "DE",
    "GB",
    "FR",
    "NL",
    "SE",
    "ES",
    "IT",
    "PL",
    "IE",
    "AT",
    "FI",
    "DK",
    "CH",
    "BE",
    "PT",
]
INDUSTRIES = ["SaaS", "Fintech", "Healthtech", "Automotive", "Ecommerce", "Logistics"]
ATS_MIX = [
    ("greenhouse", 0.47),
    ("ashby", 0.44),
    ("personio", 0.05),
    ("lever", 0.04),
]  # as in the real seed

ENGINEERING = [
    "Backend Engineer",
    "Frontend Engineer",
    "Data Engineer",
    "Product Manager",
    "Designer",
]
BUSINESS = ["Account Executive", "Customer Success Manager", "Marketing Manager", "Recruiter"]
SECURITY = [
    "Security Engineer",
    "Head of GRC",
    "Compliance Manager",
    "Information Security Manager",
    "Data Protection Officer",
]
FRAMEWORK_SENTENCES = {
    "ISO 27001": "You will help us maintain our ISO 27001 certification and prepare for audits.",
    "SOC 2": "Experience supporting SOC 2 Type II audits is required.",
    "GDPR": "Knowledge of GDPR and data protection requirements.",
    "NIS2": "You will track NIS2 obligations for our regulated customers.",
    "DORA": "Familiarity with the Digital Operational Resilience Act (DORA) is a plus.",
    "TISAX": "TISAX assessments for automotive customers.",
}
FRAMEWORK_RATE = {
    "GDPR": 0.40,
    "ISO 27001": 0.30,
    "SOC 2": 0.25,
    "DORA": 0.15,
    "NIS2": 0.08,
    "TISAX": 0.03,
}


def _rng(*parts: object) -> random.Random:
    digest = hashlib.sha256("|".join(map(str, parts)).encode()).digest()
    return random.Random(int.from_bytes(digest[:8], "big"))  # nosec B311 - synthetic data


def _pick_ats(r: random.Random) -> str:
    x, acc = r.random(), 0.0
    for name, p in ATS_MIX:
        acc += p
        if x <= acc:
            return name
    return ATS_MIX[0][0]


def make_fleet(n: int, seed: int = 7) -> list[Company]:
    out = []
    for i in range(n):
        r = _rng("company", seed, i)
        out.append(
            Company(
                name=f"Company {i:05d}",
                domain=f"co{i:05d}.example",
                country=r.choice(COUNTRIES),
                industry=r.choice(INDUSTRIES),
                ats=_pick_ats(r),
                board_token=f"co{i:05d}",
            )
        )
    return out


@dataclass(frozen=True)
class SyntheticJob:
    title: str
    description: str
    location: str
    department: str
    index: int


def board_for(token: str, seed: int = 7, version: int = 0) -> list[SyntheticJob]:
    """Jobs for one board. `version` > 0 adds roles (a changed board)."""
    base = _rng("board", seed, token)
    size = max(2, min(300, int(base.lognormvariate(3.2, 0.9))))  # median ~25, long tail
    profile = _rng("profile", seed, token)
    mentions = [f for f, p in FRAMEWORK_RATE.items() if profile.random() < p]
    has_security = profile.random() < 0.15
    enterprise = profile.random() < 0.10
    jobs: list[SyntheticJob] = []
    for i in range(size + version * 5):
        r = _rng("job", seed, token, i)
        if has_security and i < 1 + int(profile.random() * 4) + (version > 0):
            title = SECURITY[(i + version) % len(SECURITY)]
        else:
            title = r.choice(ENGINEERING + BUSINESS)
        parts = [f"We are hiring a {title} to join our growing team in {r.choice(COUNTRIES)}."]
        if mentions and r.random() < 0.25:
            parts.append(FRAMEWORK_SENTENCES[r.choice(mentions)])
        if enterprise and r.random() < 0.2:
            parts.append("You will complete customer security questionnaires.")
        parts.append("We offer remote work, learning budget and a friendly culture. " * 3)
        jobs.append(
            SyntheticJob(
                title=title,
                description=" ".join(parts),
                location=r.choice(COUNTRIES),
                department="Engineering" if title in ENGINEERING else "Operations",
                index=i,
            )
        )
    return jobs


def stable_fraction(*parts: object) -> float:
    """Deterministic value in [0, 1) used for 'does this host have a trust page' style choices."""
    return _rng(*parts).random()
