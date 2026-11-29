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
# a quote opens after a non-letter and closes before a non-letter, so apostrophes inside words
# ("You've ... you'll") are not mistaken for quotation marks
QUOTED = re.compile(r"""(?<![A-Za-z0-9])['"“‘]([^'"”’]{4,90})['"”’](?![A-Za-z0-9])""")
NUM = re.compile(r"(?<![\w.])\d[\d,]*(?:\.\d+)?%?")
YEAR = re.compile(r"^(?:19|20)\d\d$")
# "not only", "no doubt" and "no longer" are not absence claims
NEG = re.compile(
    r"\b(no(?!\s+(?:doubt|longer))|not(?!\s+only)|without|lacks?|lacking|missing|absence|absent|none)\b",
    re.I,
)
# A number is only valid for the thing it counts: "N job posts" with one framework named must equal
# that framework's count; "N open roles" must equal the job count; "N security postings" the
# security-role count. (A cited snippet can still vouch for other numbers, e.g. snapshot deltas.)
_NUM = r"(\d[\d,]*)"
POSTS_OF_FW = re.compile(_NUM + r"\s+(?:public\s+)?(?:job\s+)?(?:posts?|postings?|ads?)\b", re.I)
OPEN_ROLES = re.compile(
    _NUM + r"\s+open\s+(?:public\s+)?(?:roles|jobs|positions|vacancies)\b", re.I
)
SEC_POSTINGS = re.compile(
    _NUM + r"\s+(?:open\s+)?(?:security|compliance|security/compliance)\s+"
    r"(?:postings?|roles?|jobs?|hires?)\b",
    re.I,
)


def bound_number_problems(reason: str, inp: ScoringInput) -> list[str]:
    out: list[str] = []
    reason = re.sub(r"^\s*\+\d+\s", "", reason)  # rules-style "+12 ..." weight prefix
    named = [fw for fw, pat in FRAMEWORK_PATTERNS.items() if pat.search(reason)]
    for m in SEC_POSTINGS.finditer(reason):
        n = int(m.group(1).replace(",", ""))
        if n not in {inp.security_role_count, len(inp.security_hiring_titles)}:
            out.append(f"{n} security postings does not match the stored count")
    for m in OPEN_ROLES.finditer(reason):
        n = int(m.group(1).replace(",", ""))
        if inp.job_count and n != inp.job_count:
            out.append(f"{n} open roles does not match the stored job count ({inp.job_count})")
    if len(named) == 1:
        for m in POSTS_OF_FW.finditer(reason):
            if SEC_POSTINGS.search(reason[max(0, m.start() - 20) : m.end() + 20]):
                continue
            n = int(m.group(1).replace(",", ""))
            have = inp.framework_counts.get(named[0])
            if have is not None and n != have:
                out.append(f"{n} posts for {named[0]} does not match its stored count ({have})")
    return out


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


def numbers_in_text(text: str) -> set[float]:
    """Positive numbers a piece of evidence text states (used to let a citation vouch for them)."""
    return {n for n in _numbers(text) if n >= 0}


def check_reason(
    reason: str,
    inp: ScoringInput,
    require_anchor: bool = True,
    extra_numbers: frozenset[float] = frozenset(),
    quote_sources: tuple[str, ...] = (),
) -> Check:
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
        elif any(" ".join(ql.split()) in " ".join(src.lower().split()) for src in quote_sources):
            anchors.append(f"quote:{q}")  # verbatim text from a cited snippet, not a role title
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

    problems += bound_number_problems(reason, inp)
    allowed = allowed_numbers(inp) | set(extra_numbers)
    # numbers inside quoted spans are verbatim role titles, already verified against stored titles
    for n in _numbers(QUOTED.sub(" ", reason)):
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
