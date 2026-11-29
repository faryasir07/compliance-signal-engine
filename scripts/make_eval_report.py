"""Generate evals/report.md from the DB, the gold file and the frozen 'before' metrics."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path

from sqlalchemy import func, select, text

from cse.config import get_settings
from cse.db import make_engine, make_session_factory
from cse.evals import evaluate_scorer, fmt_pct, gold_inputs, load_gold
from cse.models import Account, Score
from cse.repositories import AccountRepo
from cse.scoring import RulesScorer
from cse.scoring.factcheck import check_reasons, supported_rate
from cse.services.score import build_scoring_input


def metrics_table(rows: list[tuple[str, dict]]) -> str:
    out = [
        "| Scorer / config | n | Accuracy | Macro-F1 | Hot P | Hot R | Hot F1 | Weighted kappa |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for name, m in rows:
        h = m["per_class"]["hot"]
        out.append(
            f"| {name} | {m['n']} | {fmt_pct(m['accuracy'])} | {m['macro_f1']:.2f} | "
            f"{h['precision']:.2f} | {h['recall']:.2f} | {h['f1']:.2f} | {m['kappa_weighted']:.2f} |"
        )
    return "\n".join(out)


def per_class_table(m: dict) -> str:
    out = ["| Class | Precision | Recall | F1 | Gold support |", "|---|---|---|---|---|"]
    for lab in ("hot", "warm", "cold"):
        c = m["per_class"][lab]
        out.append(
            f"| {lab} | {c['precision']:.2f} | {c['recall']:.2f} | {c['f1']:.2f} | {int(c['support'])} |"
        )
    return "\n".join(out)


def confusion(m: dict) -> str:
    out = ["| gold \\ predicted | cold | warm | hot |", "|---|---|---|---|"]
    for g in ("cold", "warm", "hot"):
        out.append(
            f"| {g} | "
            + " | ".join(str(m["confusion"][g][p]) for p in ("cold", "warm", "hot"))
            + " |"
        )
    return "\n".join(out)


def dist(c: dict[str, int]) -> str:
    n = sum(c.values()) or 1
    return ", ".join(
        f"{k} {c.get(k, 0)} ({fmt_pct(c.get(k, 0) / n)})" for k in ("hot", "warm", "cold")
    )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--gold", default="evals/gold.csv")
    ap.add_argument("--before", default="evals/baseline_before.json")
    ap.add_argument("--tuning", default="evals/tuning_log.json")
    ap.add_argument("--rescore", default="", help="JSON output of `cse score` for the Claude run")
    ap.add_argument("--out", default="evals/report.md")
    args = ap.parse_args()

    rows = load_gold(args.gold)
    before = json.loads(Path(args.before).read_text(encoding="utf-8"))
    tuning = json.loads(Path(args.tuning).read_text(encoding="utf-8"))
    rescore = json.loads(Path(args.rescore).read_text(encoding="utf-8-sig")) if args.rescore else {}
    factory = make_session_factory(make_engine(get_settings().database_url))
    rs = RulesScorer()
    with factory() as s:
        accounts = AccountRepo(s)
        inputs = gold_inputs(s, rows)
        all_inputs = {
            a.domain: build_scoring_input(s, a) for a in accounts.all() if a.last_collected_at
        }
        after = {
            sp or "all": evaluate_scorer(rows, inputs, lambda i: rs.score(i).tier, sp)
            for sp in ("tuning", "held_out", None)
        }
        after_tiers = Counter(rs.score(i).tier for i in all_inputs.values())

        # Claude vs rules vs gold on the held-out split (only rows scored in the latest Claude run)
        latest = accounts.latest_scores("claude_code")
        by_dom = {a.domain: a for a in accounts.all()}
        claude_tier: dict[str, str] = {}
        for r in rows:
            acc = by_dom.get(r.domain)
            sc = latest.get(acc.id) if acc else None
            if sc and r.domain in all_inputs and sc.input_hash == all_inputs[r.domain].input_hash():
                claude_tier[r.domain] = sc.tier
        cmp_inputs = {d: all_inputs[d] for d in claude_tier}
        cmp: dict[str, dict] = {}
        for sp in ("held_out", "tuning"):
            sel = [r for r in rows if r.split == sp and r.domain in claude_tier]
            if sel:
                cmp[sp] = {
                    "n": len(sel),
                    "claude": evaluate_scorer(sel, cmp_inputs, lambda i: claude_tier[i.domain], sp),
                    "rules": evaluate_scorer(sel, cmp_inputs, lambda i: rs.score(i).tier, sp),
                }

        # enterprise-language before/after
        ent_after = {
            "signals": s.execute(
                text("select count(*) from signals where type='enterprise_language'")
            ).scalar(),
            "accounts": s.execute(
                text(
                    "select count(distinct account_id) from signals where type='enterprise_language'"
                )
            ).scalar(),
        }

        # fact-check: oldest stored Claude reasons (pre-B3 prompt) re-checked against today's stored facts
        first_ids = (
            s.execute(
                select(func.min(Score.id))
                .where(Score.scorer == "claude_code")
                .group_by(Score.account_id)
            )
            .scalars()
            .all()
        )
        old_checks = []
        id_to_domain = {a.id: a.domain for a in s.scalars(select(Account))}
        bad_examples: list[tuple[str, str, list[str]]] = []
        for sid in first_ids:
            sc = s.get(Score, sid)
            if sc is None:
                continue
            dom = id_to_domain.get(sc.account_id, "")
            if dom not in all_inputs:
                continue
            for c in check_reasons(list(sc.reasons or []), all_inputs[dom]):
                old_checks.append(c)
                if not c.supported and len(bad_examples) < 6:
                    bad_examples.append((dom, c.reason, c.problems))

    mism = [r for r in rows if r.domain in inputs and rs.score(inputs[r.domain]).tier != r.label]
    held_mism = [r for r in mism if r.split == "held_out"]
    judgement = [
        r for r in rows if "torn" in r.rationale.lower() or "so lower" in r.rationale.lower()
    ]
    gold_dist = Counter(r.label for r in rows)

    L: list[str] = []
    L += ["# Evaluation report", ""]
    L += [
        "> **Read this first: the gold labels were written by Claude, not by a human.**",
        "> The person who was meant to label the sheet blind was unavailable and asked Claude to label it. The labels were",
        "> drafted *before* any scores were looked at, from `evals/README.md` and the raw evidence only, and the",
        "> draft file was hashed before tuning started (see PROGRESS.md). They are still one model's judgement, so:",
        "> Cohen's kappa between draft and human labels **does not exist**, the metrics below measure agreement",
        "> with Claude's reading of the guidelines, and the tuned rules inherit that reading. Treat the numbers as a regression",
        "> test and a calibration aid, not as proof of real-world accuracy. A human label pass is the obvious next step",
        "> (`evals/to_review.csv` is ready; replace the `gold_label` column and re-run `python scripts/make_eval_report.py`).",
        "",
    ]
    L += ["## Protocol", ""]
    L += [
        "1. `evals/README.md` guidelines written before any score or tier was inspected.",
        "2. 40 accounts selected stratified by the tier at the time (14 hot / 12 warm / 14 cold), spread over country, ATS and industry (seed 20261130).",
        "3. Labels drafted from the guidelines and raw evidence only; `evals/to_review.csv` carries no tiers, scores or labels.",
        f"4. Fixed split: **25 tuning / 15 held-out** (`evals/split.csv`, committed before any labelling). Gold distribution: {dist(dict(gold_dist))}.",
        f"5. `scripts/tune_rules.py` searched {tuning['grid_size']:,} configurations using the **tuning split only**; "
        f"{tuning['plateau_size']} tied within 0.02 macro-F1 and the one closest to the defaults was kept (least overfit). "
        "A label-free constraint required 10-20% of all 100 accounts to be hot. The tuner was run three times: the 2nd and 3rd runs fixed bugs in the tuner itself "
        "(an arbitrarily truncated candidate list, then an ambiguous volume setting that silently reused the scorer default); each run used tuning labels only.",
        "6. The held-out split was **not used to choose weights**, but it is **not clean**: it was looked at before and after each change "
        "(baseline, new features, tuned weights), and the hand-written extraction rules (procurement/sales job families excluded, financial-crime "
        "compliance excluded from GRC) were written after reading all 40 evidence rows, including held-out ones. Read the held-out "
        "numbers as 'agreement on rows the weight search never saw', not as an unbiased generalisation estimate.",
        "",
    ]
    L += ["## Second, independent labeler (inter-rater check)", ""]
    ir = json.loads(Path("evals/inter_rater.json").read_text(encoding="utf-8"))
    L += [
        f"A separate Claude instance labeled the same 40 rows seeing only `evals/README.md` and `evals/to_review.csv` (not the draft, not any score). "
        f"Agreement: **{ir['agree']}/{ir['n']}**, Cohen's kappa **{ir['kappa']:.2f}** (linear-weighted {ir['kappa_weighted']:.2f}). Labels: `evals/labels_rater2.csv`.",
        "",
        "Disagreements (gold stays the original draft, fixed before tuning):",
        "",
    ]
    L += [
        f"- `{d['domain']}` ({d['split']}): draft **{d['draft']}** - {d['draft_note']} / rater 2 **{d['labeler2']}** - {d['labeler2_note']}"
        for d in ir["disagreements"]
    ]
    L += [
        "",
        "Caveat: both raters are the same model family reading the same guidelines, so a high kappa shows the guidelines are applied "
        "consistently; it does not show they match a human buyer's judgement.",
        "",
    ]
    L += ["## Results: rules scorer before vs after", ""]
    L += [
        metrics_table(
            [
                ("before, tuning (25)", before["tuning"]),
                ("after, tuning (25)", after["tuning"]),
                ("**before, HELD-OUT (15)**", before["held_out"]),
                ("**after, HELD-OUT (15)**", after["held_out"]),
            ]
        ),
        "",
        "**Held-out (15 accounts, not used by the weight search; see the contamination note above), after:**",
        "",
        per_class_table(after["held_out"]),
        "",
        confusion(after["held_out"]),
        "",
        "With n=15 one account moves accuracy by 7 points; the held-out figure is indicative, not precise. "
        "Held-out mismatches after tuning: "
        + (
            ", ".join(
                f"`{r.domain}` (gold {r.label}, rules {rs.score(inputs[r.domain]).tier})"
                for r in held_mism
            )
            or "none"
        )
        + ".",
        "",
        "### Tier distribution across all 100 accounts",
        "",
        "| | hot | warm | cold |",
        "|---|---|---|---|",
        f"| before (hand-set weights) | {before['all100_tiers'].get('hot', 0)} | {before['all100_tiers'].get('warm', 0)} | {before['all100_tiers'].get('cold', 0)} |",
        f"| after (tuned) | {after_tiers.get('hot', 0)} | {after_tiers.get('warm', 0)} | {after_tiers.get('cold', 0)} |",
        "",
        f"Hot share went from {before['all100_tiers'].get('hot', 0)}% to {after_tiers.get('hot', 0)}% (target 10-20%).",
        "",
        "### What the tuned rules changed",
        "",
        "| Parameter | Before | After |",
        "|---|---|---|",
    ]
    bw = before["weights"]
    chosen = tuning["chosen"]
    rows_p = [
        ("`security_first_role`", bw["security_first_role"], chosen["security_first_role"]),
        ("`enterprise_language`", bw["enterprise_language"], chosen["enterprise_language"]),
        (
            "`volume_25` / `volume_100`",
            f"{bw.get('volume_25', 5)} / {bw.get('volume_100', 10)}",
            "0 / 0",
        ),
        ("`programme_bonus` (new)", "n/a", chosen["programme_bonus"]),
        ("`grc_role_bonus` (new)", "n/a", chosen["grc_role_bonus"]),
        (
            "`large_org_roles` cap (new)",
            "n/a",
            f">= {chosen['large_org_roles']} open roles cannot be hot",
        ),
        ("hot / warm thresholds", "70 / 40", f"{chosen['hot']} / {chosen['warm']}"),
        ("`framework_GDPR`", bw["framework_GDPR"], chosen["framework_GDPR"]),
    ]
    L += [f"| {a} | {b} | {c} |" for a, b, c in rows_p]
    L += ["", "## Claude vs rules vs gold", ""]
    if cmp.get("held_out"):
        h = cmp["held_out"]
        L += [
            f"Rows in the held-out split that were scored by Claude Code in the latest run, with an input unchanged since: **{h['n']} of 15**.",
            "",
            metrics_table(
                [("rules (tuned), same rows", h["rules"]), ("Claude Code, same rows", h["claude"])]
            ),
            "",
            "Claude confusion (gold rows, predicted columns):",
            "",
            confusion(h["claude"]),
            "",
        ]
        if cmp.get("tuning"):
            t = cmp["tuning"]
            L += [
                f"For context, the {t['n']} tuning-split rows that Claude also scored: "
                f"rules macro-F1 {t['rules']['macro_f1']:.2f}, Claude macro-F1 {t['claude']['macro_f1']:.2f}.",
                "",
            ]
    else:
        L += ["_Claude scores for the held-out rows are not available in this database._", ""]
    if rescore:
        L += [
            f"Run summary (`cse score --llm-top 20 --llm-gold-split held_out`): {json.dumps({k: v for k, v in rescore.items()})}.",
            "",
        ]
    chk, uns = rescore.get("llm_reasons_checked", 0), rescore.get("llm_reasons_unsupported", 0)
    L += ["## Enterprise-language false positives", ""]
    L += [
        "| | `enterprise_language` signals | accounts with one |",
        "|---|---|---|",
        f"| before | {before['enterprise_language']['signals']} | {before['enterprise_language']['accounts']} |",
        f"| after | {ent_after['signals']} | {ent_after['accounts']} |",
        "",
        "Changes: bare `procurement`, `enterprise customers/deals` and `regulated industries` no longer match (they describe the",
        "company's own buyers or suppliers); procurement/purchasing/sourcing/sales/marketing/recruiting job families are skipped;",
        "`vendor/third-party/supplier risk|security ...` now needs an assessment/review/management/questionnaire noun. Residual",
        'false positives remain (for example finance roles that mention "audit readiness").',
        "",
        "## LLM reason fact-check",
        "",
        "Every LLM reason must contain at least one checkable anchor (framework, role, number, trust-page flag, industry) and every",
        "claim must match stored facts (`scoring/factcheck.py`). Unsupported reasons are dropped; if none survive the chain falls",
        "back to the next scorer.",
        "",
    ]
    if chk:
        L += [
            f"- **New Claude run (stricter prompt, guard on):** {chk - uns} of {chk} reasons supported = **{100 * (chk - uns) / chk:.0f}%** "
            f"({uns} unsupported reasons dropped before storage).",
        ]
    if old_checks:
        rate = supported_rate(old_checks)
        L += [
            f"- **Pre-B3 Claude reasons** (the original 20-account run, re-checked against today's stored facts): "
            f"{sum(c.supported for c in old_checks)} of {len(old_checks)} supported = **{100 * rate:.0f}%**. "
            "Facts have drifted since that run (signals are re-synced to the live boards), so some failures are staleness, not hallucination.",
            "",
            "**Do not read 66% vs 80% as a regression or an improvement.** The two figures are not comparable: the first is the checker version that "
            "ran live (before the later negation / untracked-framework fixes) on raw model output; the second applies the final checker to old text "
            "against facts that have since drifted. Raw model output is not stored, so a like-for-like re-measure needs a new Claude run.",
            "",
            "Examples the checker rejects:",
            "",
        ]
        L += [f'  - `{d}`: "{r}" -> {"; ".join(p)}' for d, r, p in bad_examples]
    L += [
        "",
        "## Judgement-call labels",
        "",
        "These gold rows were close calls resolved toward the lower label; a human reviewer should look at them first:",
        "",
    ]
    L += [f"- `{r.domain}` ({r.split}) = **{r.label}**: {r.rationale}" for r in judgement]
    L += [
        "",
        "## Limitations",
        "",
        "- Gold labels come from the same model family that scores accounts; shared blind spots will not show up here.",
        "- 40 labelled accounts, 15 held out: confidence intervals are wide. Treat F1 differences below ~0.1 as noise.",
        "- Evidence is a snapshot of public job posts; tiers are about *current* public signals, not purchase intent.",
        "- The hot-rate constraint used the features (not labels) of all 100 accounts, including held-out ones.",
        "",
    ]
    Path(args.out).write_text("\n".join(L), encoding="utf-8", newline="\n")
    print(
        f"wrote {args.out}: after held-out macroF1={after['held_out']['macro_f1']:.2f}, hot={after_tiers.get('hot', 0)}"
    )


if __name__ == "__main__":
    main()
