"""Deterministic, explainable scorer. Every point in the score maps to a human-readable reason.

The weights encode the labeling guidelines in `evals/README.md` and were tuned on the tuning
split of the gold set only (see `evals/report.md`).
"""

from __future__ import annotations

import hashlib
import json

from cse.scoring.base import HOT, WARM, ScoreResult, ScoringInput, tier_for

WEIGHTS: dict[str, int] = {
    "framework_ISO 27001": 20,
    "framework_SOC 2": 20,
    "framework_TISAX": 20,
    "framework_NIS2": 12,
    "framework_DORA": 12,
    "framework_GDPR": 8,
    "framework_cap": 45,
    # a framework named inside a security/compliance role's own posting = programme-level evidence
    "programme_bonus": 0,  # tuned to 0: no gain on the tuning split (kept as a knob)
    "grc_role_bonus": 10,
    "security_first_role": 8,
    "security_extra_role": 5,
    "security_cap": 25,
    "enterprise_language": 5,
    "volume_25": 0,  # tuned to 0: open-role volume did not help separate gold labels
    "volume_100": 0,
    "change_new_security_role": 8,
    "change_new_framework": 8,
    "change_roles_up": 4,
    "no_trust_center_gap": 8,
    "tisax_automotive_bonus": 10,
    "dora_fintech_bonus": 5,
    "regulated_industry": 4,
    # guideline rules 5 and "programme-level": 0 disables
    "large_org_roles": 300,  # open roles at/above which an account cannot be hot
    "hot_gate": 0,  # 1: hot requires programme-level evidence (framework in a security/GRC role)
}

REGULATED = {"fintech", "healthtech", "automotive"}


class RulesScorer:
    name = "rules"

    def __init__(
        self,
        weights: dict[str, int] | None = None,
        hot: int = HOT,
        warm: int = WARM,
    ) -> None:
        self.w = {**WEIGHTS, **(weights or {})}
        self.hot, self.warm = hot, warm

    @property
    def version(self) -> str:
        """Short hash of weights + thresholds; stored scores are stale when it changes."""
        blob = json.dumps([self.w, self.hot, self.warm], sort_keys=True)
        return hashlib.sha256(blob.encode()).hexdigest()[:8]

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

        programme = bool(inp.frameworks_in_security_roles)
        if programme and w["programme_bonus"]:
            pts += w["programme_bonus"]
            reasons.append(
                f"+{w['programme_bonus']} {', '.join(inp.frameworks_in_security_roles)} named "
                f"inside a security/compliance role posting (programme-level evidence)"
            )
        if inp.grc_roles and w["grc_role_bonus"]:
            pts += w["grc_role_bonus"]
            reasons.append(
                f"+{w['grc_role_bonus']} dedicated GRC/privacy/compliance role: "
                f"'{inp.grc_roles[0]}'"
            )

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
        if inp.enterprise_mentions and w["enterprise_language"]:
            pts += w["enterprise_language"]
            reasons.append(
                f"+{w['enterprise_language']} buyer-side security/vendor-risk diligence wording "
                f"in postings"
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
        ceiling = self.hot - 1
        if score > ceiling:
            if w["large_org_roles"] and inp.job_count >= w["large_org_roles"]:
                score = ceiling
                reasons.append(
                    f"capped at {ceiling}: very large organisation ({inp.job_count} open roles) "
                    f"likely has an established GRC function"
                )
            elif w["hot_gate"] and not (programme or inp.grc_roles):
                score = ceiling
                reasons.append(
                    f"capped at {ceiling}: no programme-level evidence (no framework named in a "
                    f"security/compliance role, no dedicated GRC role)"
                )
        if not reasons:
            reasons = ["No public compliance or security-hiring signals found"]
        tier = tier_for(score, self.hot, self.warm)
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
