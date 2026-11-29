"""Deterministic, explainable scorer. Every point in the score maps to a human-readable reason."""

from __future__ import annotations

from cse.scoring.base import ScoreResult, ScoringInput, tier_for

WEIGHTS: dict[str, int] = {
    "framework_ISO 27001": 20,
    "framework_SOC 2": 20,
    "framework_TISAX": 20,
    "framework_NIS2": 12,
    "framework_DORA": 12,
    "framework_GDPR": 8,
    "framework_cap": 45,
    "security_first_role": 15,
    "security_extra_role": 5,
    "security_cap": 25,
    "enterprise_language": 10,
    "volume_25": 5,
    "volume_100": 10,
    "change_new_security_role": 8,
    "change_new_framework": 8,
    "change_roles_up": 4,
    "no_trust_center_gap": 8,
    "tisax_automotive_bonus": 10,
    "dora_fintech_bonus": 5,
    "regulated_industry": 4,
}

REGULATED = {"fintech", "healthtech", "automotive"}


class RulesScorer:
    name = "rules"

    def __init__(self, weights: dict[str, int] | None = None) -> None:
        self.w = {**WEIGHTS, **(weights or {})}

    def score(self, inp: ScoringInput) -> ScoreResult:
        w = self.w
        pts = 0
        reasons: list[str] = []
        fws = sorted(inp.framework_counts)

        fw_pts = 0
        for fw in fws:
            p = w.get(f"framework_{fw}", 0)
            if p:
                fw_pts += p
                reasons.append(f"+{p} public job posts mention {fw} ({inp.framework_counts[fw]}x)")
        fw_pts = min(fw_pts, w["framework_cap"])
        pts += fw_pts

        n_sec = len(inp.security_hiring_titles)
        if n_sec:
            sec = min(
                w["security_first_role"] + (n_sec - 1) * w["security_extra_role"],
                w["security_cap"],
            )
            pts += sec
            reasons.append(
                f"+{sec} hiring {n_sec} security/compliance role(s), e.g. "
                f"'{inp.security_hiring_titles[0]}'"
            )
        if inp.enterprise_mentions:
            pts += w["enterprise_language"]
            reasons.append(
                f"+{w['enterprise_language']} enterprise/procurement language in postings"
            )
        if inp.job_count >= 100:
            pts += w["volume_100"]
            reasons.append(
                f"+{w['volume_100']} large hiring footprint ({inp.job_count} open roles)"
            )
        elif inp.job_count >= 25:
            pts += w["volume_25"]
            reasons.append(
                f"+{w['volume_25']} sizeable hiring footprint ({inp.job_count} open roles)"
            )

        ch = inp.change
        if ch.history:  # "why now" points: only with two snapshots to compare
            if ch.new_security_roles:
                pts += w["change_new_security_role"]
                reasons.append(
                    f"+{w['change_new_security_role']} new security/compliance role since the "
                    f"last snapshot: '{ch.new_security_roles[0]}'"
                )
            if ch.new_frameworks:
                pts += w["change_new_framework"]
                reasons.append(
                    f"+{w['change_new_framework']} newly mentions {', '.join(ch.new_frameworks)} "
                    f"in job posts"
                )
            if ch.open_roles_delta >= 10:
                pts += w["change_roles_up"]
                reasons.append(
                    f"+{w['change_roles_up']} open roles up by {ch.open_roles_delta} "
                    f"since the last snapshot"
                )

        industry = (inp.industry or "").lower()
        if "TISAX" in fws and industry == "automotive":
            pts += w["tisax_automotive_bonus"]
            reasons.append(
                f"+{w['tisax_automotive_bonus']} TISAX demand in the automotive supply chain"
            )
        if "DORA" in fws and industry == "fintech":
            pts += w["dora_fintech_bonus"]
            reasons.append(f"+{w['dora_fintech_bonus']} DORA applies to financial entities")
        if industry in REGULATED and (fws or n_sec):
            pts += w["regulated_industry"]
            reasons.append(f"+{w['regulated_industry']} regulated industry ({inp.industry})")
        if (fws or n_sec) and inp.has_trust_page is False and inp.has_security_txt is False:
            pts += w["no_trust_center_gap"]
            reasons.append(
                f"+{w['no_trust_center_gap']} compliance activity but no public trust page"
            )

        score = max(0, min(100, pts))
        if not reasons:
            reasons = ["No public compliance or security-hiring signals found"]
        tier = tier_for(score)
        return ScoreResult(
            score=score,
            tier=tier,
            frameworks=fws,
            reasons=reasons,
            next_action=next_action(tier, fws, n_sec > 0),
        )


def next_action(tier: str, frameworks: list[str], security_hiring: bool) -> str:
    fw = ", ".join(frameworks[:2]) if frameworks else "compliance readiness"
    if tier == "hot":
        return f"Call this week: open on {fw} audit readiness; ask who owns the programme today."
    if tier == "warm":
        hook = "security hiring" if security_hiring else fw
        return f"Add to nurture sequence referencing {hook}; re-check in 30 days."
    return "No action; keep monitoring for new compliance or security-hiring signals."
