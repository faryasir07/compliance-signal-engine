"""Citation verifier: a claim reaches the brief only if its citations really support it.

A claim is verified when ALL of these hold:

1. it cites at least one evidence id and every id exists in the account's evidence index;
2. its `quote`, if given, appears verbatim (whitespace/case-normalised) in a cited snippet;
3. every framework it names appears in at least one cited evidence (label or snippet);
4. every quoted role title it contains appears in a cited evidence;
5. it passes the stored-facts check (`scoring.factcheck`): frameworks/roles/counts/flags match the
   account's data; numbers may also be vouched for by a cited snippet;
6. it makes no trend claim unless the account has two snapshots.
"""

from __future__ import annotations

import re

from cse.brief.models import Brief, Claim, Evidence, Verdict, VerifiedBrief
from cse.extraction import FRAMEWORK_PATTERNS
from cse.privacy import has_pii
from cse.scoring.base import ScoringInput
from cse.scoring.factcheck import QUOTED, check_reason, numbers_in_text
from cse.scoring.guards import mentions_trend


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s.replace("…", "...")).strip().strip(".").lower()


def verify_claim(claim: Claim, index: dict[str, Evidence], inp: ScoringInput) -> list[str]:
    problems: list[str] = []
    if not claim.text.strip():
        return ["empty claim"]
    if not claim.cites:
        return ["no citation"]
    unknown = [c for c in claim.cites if c not in index]
    if unknown:
        problems.append(f"cites unknown evidence {unknown}")
    cited = [index[c] for c in claim.cites if c in index]
    if not cited:
        return problems
    haystacks = [_norm(f"{e.label} {e.snippet}") for e in cited]

    if has_pii(claim.text) or (isinstance(claim.quote, str) and has_pii(claim.quote)):
        problems.append("contains an email address or phone number")
    if claim.quote is not None:
        if not isinstance(claim.quote, str):
            problems.append("quote is not text")
        else:
            q = _norm(claim.quote)
            words = {w for w in re.findall(r"[a-z0-9]{3,}", q)}
            text_words = set(re.findall(r"[a-z0-9]{3,}", claim.text.lower()))
            if len(q) < 4 or not any(q in h for h in haystacks):
                problems.append(f"quote {claim.quote!r} is not in the cited evidence")
            elif words and not (
                words & text_words
                or re.sub(r"[^a-z0-9]", "", q) in re.sub(r"[^a-z0-9]", "", claim.text.lower())
                or any(  # same framework under another name ("DSGVO" for GDPR)
                    p.search(claim.quote) and p.search(claim.text)
                    for p in FRAMEWORK_PATTERNS.values()
                )
            ):
                problems.append(f"quote {claim.quote!r} is unrelated to the claim text")
    for fw, pat in FRAMEWORK_PATTERNS.items():
        if pat.search(claim.text) and not any(pat.search(f"{e.label} {e.snippet}") for e in cited):
            problems.append(f"names {fw} but no cited evidence mentions it")
    for title in QUOTED.findall(claim.text):
        t = _norm(title)
        if not any(t in h for h in haystacks):
            problems.append(f"quoted '{title}' is not in the cited evidence")

    vouched = frozenset(n for e in cited for n in numbers_in_text(e.snippet))
    sources = tuple(e.snippet for e in cited)
    problems += check_reason(claim.text, inp, extra_numbers=vouched, quote_sources=sources).problems
    if not inp.change.history and mentions_trend(claim.text):
        problems.append("trend claim without two snapshots")
    return problems


def _safe_verdict(claim: Claim, index: dict[str, Evidence], inp: ScoringInput) -> Verdict:
    """Malformed model output must drop one claim, never crash the brief."""
    try:
        return Verdict(claim, verify_claim(claim, index, inp))
    except Exception as e:
        return Verdict(claim, [f"could not be verified ({type(e).__name__})"])


def verify_brief(brief: Brief, evidence: list[Evidence], inp: ScoringInput) -> VerifiedBrief:
    index = {e.id: e for e in evidence}
    return VerifiedBrief(
        brief,
        evidence,
        [_safe_verdict(c, index, inp) for c in brief.claims],
        [_safe_verdict(c, index, inp) for c in brief.talk_track],
    )
