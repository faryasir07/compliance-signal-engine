"""Deterministic signal extraction from public job postings."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from cse.adapters.base import JobPost

FRAMEWORK_PATTERNS: dict[str, re.Pattern[str]] = {
    "ISO 27001": re.compile(r"\bISO[\s/\-]*(?:IEC)?[\s/\-]*27001\b", re.I),
    "SOC 2": re.compile(r"\bSOC[\s\-]?2\b", re.I),
    "TISAX": re.compile(r"\bTISAX\b", re.I),
    "GDPR": re.compile(r"\b(?:GDPR|DSGVO|General Data Protection Regulation)\b", re.I),
    "NIS2": re.compile(r"\bNIS[\s\-]?2\b", re.I),
    # case-sensitive: avoids first names such as "Dora"
    "DORA": re.compile(r"\bDORA\b|\bDigital Operational Resilience\b"),
}

# "DORA" is also the DevOps Research & Assessment metric set; reject those contexts.
REJECT_CONTEXT: dict[str, re.Pattern[str]] = {
    "DORA": re.compile(
        r"devops|metrics?\b|\bSPACE\b|four keys|deployment frequency|lead time|cycle time", re.I
    ),
}

SECURITY_TITLE = re.compile(
    r"\b(security|infosec|ciso|grc|compliance|data protection|dpo|privacy|"
    r"risk (?:manager|analyst|officer)|trust|cyber|soc analyst|penetration|appsec)\b",
    re.I,
)
# Avoid "Security Guard"-style or sales titles that merely contain the word.
SECURITY_TITLE_EXCLUDE = re.compile(
    r"\b(sales|account executive|sdr|bdr|recruit|marketing)\b", re.I
)

# Buyer-side security/compliance diligence wording only. Sales copy ("enterprise customers"),
# bare "procurement", and generic "regulated industries" describe someone else's needs: excluded.
ENTERPRISE_PATTERNS = re.compile(
    r"(security questionnaires?|due diligence questionnaires?|"
    r"(?:vendor|supplier|third[\s-]party) (?:security|risk) "
    r"(?:assessments?|reviews?|management|managers?|questionnaires?|due diligence)|"
    r"\bTPRM\b|"
    r"(?:customer|client)s?[' ]? (?:security|compliance) (?:reviews?|requirements?|audits?)|"
    r"audit[\s-]?readiness|audits? readiness)",
    re.I,
)
# Job families whose text talks about procurement/sales as their *work*, not as a compliance need.
ENTERPRISE_TITLE_EXCLUDE = re.compile(
    r"\b(procurement|purchas\w*|sourcing|buyer|supply chain|category manager|accounts? payable|"
    r"sales|account (?:executive|manager)|business development|sdr|bdr|customer success|"
    r"marketing|recruit\w*|talent)\b",
    re.I,
)
GRC_TITLE = re.compile(
    r"\b(grc|compliance|governance|assurance|audit|dpo|data protection|privacy|"
    r"(?:third[\s-]party|information security|security|it) risk)\b",
    re.I,
)
NON_SECURITY_COMPLIANCE = re.compile(
    r"\b(aml|kyc|fraud|sanctions?|trade|credit|financial crime|ctf|cft|"
    r"employee relations|accounting)\b",
    re.I,
)

SIGNAL_TYPES = (
    "framework_mention",
    "security_hiring",
    "enterprise_language",
    "hiring_volume",
)


@dataclass(frozen=True)
class SignalCandidate:
    type: str
    evidence_url: str
    snippet: str
    framework: str | None = None


def content_hash(account_id: int, sig: SignalCandidate) -> str:
    key = "|".join([str(account_id), sig.type, sig.framework or "", sig.evidence_url, sig.snippet])
    return hashlib.sha256(key.encode()).hexdigest()


def _context(text: str, start: int, end: int, width: int = 90) -> str:
    """Snippet around a match, trimmed to word boundaries."""
    lo, hi = max(0, start - width), min(len(text), end + width)
    chunk = re.sub(r"\s+", " ", text[lo:hi]).strip()
    if lo > 0 and " " in chunk:
        chunk = "…" + chunk.split(" ", 1)[1]
    if hi < len(text) and " " in chunk:
        chunk = chunk.rsplit(" ", 1)[0] + "…"
    return chunk


def is_grc_role(title: str) -> bool:
    """Dedicated governance/risk/compliance/privacy role (financial-crime compliance excluded)."""
    return bool(GRC_TITLE.search(title)) and not NON_SECURITY_COMPLIANCE.search(title)


def is_security_role(title: str) -> bool:
    return bool(SECURITY_TITLE.search(title)) and not SECURITY_TITLE_EXCLUDE.search(title)


def extract_signals(
    posts: list[JobPost], now: datetime | None = None, board_url: str = ""
) -> list[SignalCandidate]:
    now = now or datetime.now(UTC)
    out: list[SignalCandidate] = []
    seen: set[tuple[str, str, str]] = set()
    for post in posts:
        text = f"{post.title}. {post.description}"
        for fw, pat in FRAMEWORK_PATTERNS.items():
            if (fw, post.url, "fw") in seen:
                continue
            reject = REJECT_CONTEXT.get(fw)
            for m in pat.finditer(text):
                if reject and reject.search(text[max(0, m.start() - 30) : m.end() + 30]):
                    continue
                seen.add((fw, post.url, "fw"))
                out.append(
                    SignalCandidate(
                        "framework_mention", post.url, _context(text, m.start(), m.end()), fw
                    )
                )
                break
        if is_security_role(post.title):
            out.append(SignalCandidate("security_hiring", post.url, post.title.strip()))
        em = (
            None
            if ENTERPRISE_TITLE_EXCLUDE.search(post.title)
            else ENTERPRISE_PATTERNS.search(text)
        )
        if em:
            out.append(
                SignalCandidate(
                    "enterprise_language", post.url, _context(text, em.start(), em.end())
                )
            )
    # Hiring VOLUME (a level at one point in time). Velocity needs two snapshots: see changes.py.
    # Bucketed so the signal is stable between runs unless the level changes.
    total = len(posts)
    if total >= 10:
        bucket = (total // 10) * 10
        out.append(SignalCandidate("hiring_volume", board_url, f"{bucket}+ open roles"))
    recent = sum(1 for p in posts if p.posted_at and p.posted_at >= now - timedelta(days=30))
    if recent >= 5:
        bucket = (recent // 5) * 5
        out.append(
            SignalCandidate(
                "hiring_volume", board_url, f"{bucket}+ roles published in last 30 days"
            )
        )
    return out
