"""Reason fact-check: every LLM reason must be backed by stored facts.

`ScoringInput` is built only from stored signals and account fields, so "backed by the input"
means "backed by a stored signal or evidence URL". A reason passes when

1. it contains at least one *checkable anchor* (a framework, a role term or quoted title, a number,
   a trust-page / security.txt claim, or the account's industry), and
2. every claim it makes is true: frameworks named are present, quoted titles exist, numbers match a
   known count, role terms appear in an open security/compliance title, trust-page claims match.

Fluff ("regulated EU fintech amplifies near-term demand") has no anchor and fails by design.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from cse.extraction import FRAMEWORK_PATTERNS
from cse.scoring.base import ScoreResult, ScoringInput

NUMBER_WORDS = {
    w: i
    for i, w in enumerate(
        ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"]
    )
}
ROLE_TERMS = re.compile(
    r"\b(ciso|dpo|grc|data protection officer|compliance (?:officer|manager|lead|analyst)|"
    r"security (?:engineer|architect|analyst|manager|lead|officer)|"
    r"information security (?:manager|officer|specialist)|head of (?:security|compliance|grc))\b",
    re.I,
)
QUOTED = re.compile(r"""['"“‘]([^'"”’]{4,90})['"”’]""")
NUM = re.compile(r"(?<![\w.])\d[\d,]*(?:\.\d+)?%?")
YEAR = re.compile(r"^(?:19|20)\d\d$")
NEG = re.compile(r"\b(no|not|without|lacks?|lacking|missing|absence|absent|none)\b", re.I)
UNTRACKED_FRAMEWORKS = re.compile(
    r"\b(HIPAA|PCI[\s\-]?DSS|NIST|ISO[\s/\-]*2?7701|CCPA|SOX|HITRUST|FISMA|MiCA|PSD\d|C5)\b", re.I
)
_FW_STRIP = re.compile(
    r"ISO[\s/\-]*(?:IEC)?[\s/\-]*\d{4,5}|SOC[\s\-]?2|NIS[\s\-]?2|PCI[\s\-]?DSS|NIST\s*\d*|"
    r"MiCA|PSD\d|EU AI Act|\bC5\b|HIPAA|SOX",
    re.I,
)


NEG_AFTER = re.compile(
    r"^\W*(?:is |are |was |were )?(?:missing|absent|lacking|"
    r"not (?:found|present|published|available)|does not exist|doesn't exist)\b",
    re.I,
)


def negated(text: str, start: int, end: int | None = None, window: int = 24) -> bool:
    """True if the claim at [start, end) is negated: a cue just before ("no SOC 2 evidence") or
    a short cue right after ("security.txt is missing"). A bare "no" after the match is NOT a cue,
    so "has a trust page but no security.txt" is not read as denying the trust page."""
    before = bool(NEG.search(text[max(0, start - window) : start]))
    after = end is not None and bool(NEG_AFTER.search(text[end : end + 30]))
    return before or after


@dataclass
class Check:
    reason: str
    supported: bool
    problems: list[str] = field(default_factory=list)
    anchors: list[str] = field(default_factory=list)


def allowed_numbers(inp: ScoringInput) -> set[float]:
    ch = inp.change
    nums: set[float] = {
        inp.job_count,
        len(inp.security_hiring_titles),
        inp.security_role_count,
        len(inp.grc_roles),
        inp.enterprise_mentions,
        len(inp.framework_counts),
        sum(inp.framework_counts.values()),
        abs(ch.open_roles_delta),
        len(ch.new_security_roles),
        len(ch.new_frameworks),
        *inp.framework_counts.values(),
    }
    if ch.window_days is not None:
        nums |= {ch.window_days, round(ch.window_days), round(ch.window_days, 1)}
    return {float(n) for n in nums if n}


def _numbers(text: str) -> list[float]:
    cleaned = _FW_STRIP.sub(" ", text)
    cleaned = re.sub(r"^\s*\+\d+\s", "", cleaned)  # rules-style "+12 ..." point prefix
    out: list[float] = []
    for tok in NUM.findall(cleaned):
        raw = tok.rstrip("%").replace(",", "")
        if tok.endswith("%"):
            out.append(-1.0)  # a percentage is never directly stored: unverifiable
            continue
        if YEAR.match(raw):
            continue
        out.append(float(raw))
    out += [
        float(v) for w, v in NUMBER_WORDS.items() if v > 1 and re.search(rf"\b{w}\b", cleaned, re.I)
    ]
    return out


def check_reason(reason: str, inp: ScoringInput, require_anchor: bool = True) -> Check:
    problems: list[str] = []
    anchors: list[str] = []
    titles = [t.lower() for t in inp.security_hiring_titles]
    joined_titles = " | ".join(titles)

    for fw, pat in FRAMEWORK_PATTERNS.items():
        for m in pat.finditer(reason):
            present = fw in inp.framework_counts
            if negated(reason, m.start(), m.end()):  # claims the framework is absent
                if present:
                    problems.append(f"says {fw} is absent but {fw} signals are stored")
                else:
                    anchors.append(f"absent:{fw}")
            elif present:
                anchors.append(f"framework:{fw}")
            else:
                problems.append(f"names {fw} but no {fw} signal is stored")
            break
    for m in UNTRACKED_FRAMEWORKS.finditer(reason):
        problems.append(f"names {m.group(0)}, which is not a tracked framework (unverifiable)")

    for q in QUOTED.findall(reason):
        ql = q.lower().strip()
        if any(ql in t or t in ql for t in titles):
            anchors.append(f"title:{q}")
        else:
            problems.append(f"quoted role '{q}' is not an open security/compliance title")

    for m in ROLE_TERMS.finditer(reason):
        term = m.group(0).lower()
        have = term in joined_titles or term.replace("information ", "") in joined_titles
        if negated(reason, m.start(), m.end()):  # "no CISO role is open"
            (
                problems.append(f"says no '{term}' but such a role is stored")
                if have
                else anchors.append(f"absent:{term}")
            )
        elif have:
            anchors.append(f"role:{term}")
        else:
            problems.append(f"mentions role '{term}' but no such open role is stored")

    allowed = allowed_numbers(inp)
    for n in _numbers(reason):
        if n in allowed:
            anchors.append(f"number:{n:g}")
        else:
            problems.append(f"number {n:g} matches no stored count" if n >= 0 else "unverifiable %")

    low = reason.lower()
    for label, flag, flag_re in (
        ("trust page", inp.has_trust_page, r"trust (?:page|cent(?:er|re))"),
        ("security.txt", inp.has_security_txt, r"security\.txt"),
    ):
        for m in re.finditer(flag_re, low):
            claim_absent = negated(low, m.start(), m.end(), window=30)
            if flag is None:
                problems.append(f"{label} status is unknown")
            elif flag == claim_absent:  # says absent but present (or vice versa)
                problems.append(f"{label} claim contradicts stored status")
            else:
                anchors.append(f"flag:{label}")
            break

    if inp.industry and re.search(rf"\b{re.escape(inp.industry.lower())}\b", low):
        anchors.append(f"industry:{inp.industry}")
    if inp.enterprise_mentions and re.search(r"questionnaire|vendor risk|third[- ]party risk", low):
        anchors.append("enterprise_wording")

    if require_anchor and not anchors and not problems:
        problems.append("no checkable claim (not backed by any stored signal)")
    return Check(reason, not problems, problems, sorted(set(anchors)))


def check_reasons(reasons: list[str], inp: ScoringInput) -> list[Check]:
    return [check_reason(r, inp) for r in reasons]


def supported_rate(checks: list[Check]) -> float:
    return sum(c.supported for c in checks) / len(checks) if checks else 1.0


def filter_supported(res: ScoreResult, inp: ScoringInput) -> tuple[ScoreResult, int]:
    """Drop unsupported reasons, unknown frameworks and a false next action.

    Raises ValueError if no reason survives (the caller falls back to the next scorer).
    Returns the cleaned result and the number of reasons dropped.
    """
    checks = check_reasons(res.reasons, inp)
    kept = [c.reason for c in checks if c.supported]
    dropped = len(checks) - len(kept)
    if not kept:
        raise ValueError("no reason is backed by stored signals")
    update: dict[str, object] = {}
    if dropped:
        update["reasons"] = kept
    fws = [f for f in res.frameworks if f in inp.framework_counts]
    if fws != res.frameworks:
        update["frameworks"] = fws
    if not check_reason(res.next_action, inp, require_anchor=False).supported:
        from cse.scoring.rules import next_action  # local import: rules imports base only

        update["next_action"] = next_action(res.tier, fws, bool(inp.security_hiring_titles))
    return (res.model_copy(update=update) if update else res), dropped
