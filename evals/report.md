# Evaluation report

> **Read this first: the gold labels were written by Claude, not by a human.**
> The person who was meant to label the sheet blind was unavailable and asked Claude to label it. The labels were
> drafted *before* any scores were looked at, from `evals/README.md` and the raw evidence only, and the
> draft file was hashed before tuning started (see PROGRESS.md). They are still one model's judgement, so:
> Cohen's kappa between draft and human labels **does not exist**, the metrics below measure agreement
> with Claude's reading of the guidelines, and the tuned rules inherit that reading. Treat the numbers as a regression
> test and a calibration aid, not as proof of real-world accuracy. A human label pass is the obvious next step
> (`evals/to_review.csv` is ready; replace the `gold_label` column and re-run `python scripts/make_eval_report.py`).

## Protocol

1. `evals/README.md` guidelines written before any score or tier was inspected.
2. 40 accounts selected stratified by the tier at the time (14 hot / 12 warm / 14 cold), spread over country, ATS and industry (seed 20261130).
3. Labels drafted from the guidelines and raw evidence only; `evals/to_review.csv` carries no tiers, scores or labels.
4. Fixed split: **25 tuning / 15 held-out** (`evals/split.csv`, committed before any labelling). Gold distribution: hot 8 (20%), warm 15 (38%), cold 17 (42%).
5. `scripts/tune_rules.py` searched 51,840 configurations using the **tuning split only**; 30 tied within 0.02 macro-F1 and the one closest to the defaults was kept (least overfit). A label-free constraint required 10-20% of all 100 accounts to be hot. The tuner was run three times: the 2nd and 3rd runs fixed bugs in the tuner itself (an arbitrarily truncated candidate list, then an ambiguous volume setting that silently reused the scorer default); each run used tuning labels only.
6. The held-out split was **not used to choose weights**, but it is **not clean**: it was looked at before and after each change (baseline, new features, tuned weights), and the hand-written extraction rules (procurement/sales job families excluded, financial-crime compliance excluded from GRC) were written after reading all 40 evidence rows, including held-out ones. Read the held-out numbers as 'agreement on rows the weight search never saw', not as an unbiased generalisation estimate.

## Second, independent labeler (inter-rater check)

A separate Claude instance labeled the same 40 rows seeing only `evals/README.md` and `evals/to_review.csv` (not the draft, not any score). Agreement: **39/40**, Cohen's kappa **0.96** (linear-weighted 0.97). Labels: `evals/labels_rater2.csv`.

Disagreements (gold stays the original draft, fixed before tuning):

- `ouraring.com` (tuning): draft **hot** - Compliance Engineer producing SOC 2/SOX audit evidence plus a security engineer role; ~99 roles / rater 2 **warm** - compliance engineer for SOC 2 evidence but 99 roles and thin corroboration; torn so lower

Caveat: both raters are the same model family reading the same guidelines, so a high kappa shows the guidelines are applied consistently; it does not show they match a human buyer's judgement.

## Results: rules scorer before vs after

| Scorer / config | n | Accuracy | Macro-F1 | Hot P | Hot R | Hot F1 | Weighted kappa |
|---|---|---|---|---|---|---|---|
| before, tuning (25) | 25 | 60% | 0.58 | 0.33 | 0.75 | 0.46 | 0.55 |
| after, tuning (25) | 25 | 84% | 0.80 | 0.60 | 0.75 | 0.67 | 0.80 |
| **before, HELD-OUT (15)** | 15 | 80% | 0.80 | 0.80 | 1.00 | 0.89 | 0.78 |
| **after, HELD-OUT (15)** | 15 | 93% | 0.94 | 1.00 | 1.00 | 1.00 | 0.92 |

**Held-out (15 accounts, not used by the weight search; see the contamination note above), after:**

| Class | Precision | Recall | F1 | Gold support |
|---|---|---|---|---|
| hot | 1.00 | 1.00 | 1.00 | 4 |
| warm | 1.00 | 0.80 | 0.89 | 5 |
| cold | 0.86 | 1.00 | 0.92 | 6 |

| gold \ predicted | cold | warm | hot |
|---|---|---|---|
| cold | 6 | 0 | 0 |
| warm | 1 | 4 | 0 |
| hot | 0 | 0 | 4 |

With n=15 one account moves accuracy by 7 points; the held-out figure is indicative, not precise. Held-out mismatches after tuning: `intercom.com` (gold warm, rules cold).

### Tier distribution across all 100 accounts

| | hot | warm | cold |
|---|---|---|---|
| before (hand-set weights) | 30 | 21 | 49 |
| after (tuned) | 19 | 24 | 57 |

Hot share went from 30% to 19% (target 10-20%).

### What the tuned rules changed

| Parameter | Before | After |
|---|---|---|
| `security_first_role` | 15 | 8 |
| `enterprise_language` | 10 | 5 |
| `volume_25` / `volume_100` | 5 / 10 | 0 / 0 |
| `programme_bonus` (new) | n/a | 0 |
| `grc_role_bonus` (new) | n/a | 10 |
| `large_org_roles` cap (new) | n/a | >= 300 open roles cannot be hot |
| hot / warm thresholds | 70 / 40 | 70 / 40 |
| `framework_GDPR` | 8 | 8 |

## Claude vs rules vs gold

Rows in the held-out split that were scored by Claude Code in the latest run, with an input unchanged since: **15 of 15**.

| Scorer / config | n | Accuracy | Macro-F1 | Hot P | Hot R | Hot F1 | Weighted kappa |
|---|---|---|---|---|---|---|---|
| rules (tuned), same rows | 15 | 93% | 0.94 | 1.00 | 1.00 | 1.00 | 0.92 |
| Claude Code, same rows | 15 | 87% | 0.88 | 1.00 | 1.00 | 1.00 | 0.84 |

Claude confusion (gold rows, predicted columns):

| gold \ predicted | cold | warm | hot |
|---|---|---|---|
| cold | 4 | 2 | 0 |
| warm | 0 | 5 | 0 |
| hot | 0 | 0 | 4 |

For context, the 6 tuning-split rows that Claude also scored: rules macro-F1 0.42, Claude macro-F1 0.55.

Run summary (`cse score --llm-top 20 --llm-gold-split held_out`): {"llm_scored": 33, "llm_fallback": 0, "llm_reasons_checked": 161, "llm_reasons_unsupported": 54, "runs": 2}.

## Enterprise-language false positives

| | `enterprise_language` signals | accounts with one |
|---|---|---|
| before | 879 | 79 |
| after | 47 | 26 |

Changes: bare `procurement`, `enterprise customers/deals` and `regulated industries` no longer match (they describe the
company's own buyers or suppliers); procurement/purchasing/sourcing/sales/marketing/recruiting job families are skipped;
`vendor/third-party/supplier risk|security ...` now needs an assessment/review/management/questionnaire noun. Residual
false positives remain (for example finance roles that mention "audit readiness").

## LLM reason fact-check

Every LLM reason must contain at least one checkable anchor (framework, role, number, trust-page flag, industry) and every
claim must match stored facts (`scoring/factcheck.py`). Unsupported reasons are dropped; if none survive the chain falls
back to the next scorer.

- **New Claude run (stricter prompt, guard on):** 107 of 161 reasons supported = **66%** (54 unsupported reasons dropped before storage).
- **Pre-B3 Claude reasons** (the original 20-account run, re-checked against today's stored facts): 111 of 139 supported = **80%**. Facts have drifted since that run (signals are re-synced to the live boards), so some failures are staleness, not hallucination.

Examples the checker rejects:

  - `satispay.com`: "Active hiring of Senior Regulatory Compliance Officers including a Luxembourg-relocation role indicates expanding regulated-entity footprint requiring multi-jurisdiction compliance programs" -> no checkable claim (not backed by any stored signal)
  - `satispay.com`: "High hiring velocity (70) with 79 open roles suggests rapid scaling that typically accelerates audit and certification timelines" -> number 70 matches no stored count
  - `tide.co`: "Velocity of 90 and 94 open roles suggest rapid growth requiring automated compliance controls" -> number 90 matches no stored count
  - `ledger.com`: "Velocity of 10 and five concurrent security-leadership roles suggest rapid security org build-out with budget allocated" -> number 10 matches no stored count
  - `tandemhealth.ai`: "13 enterprise mentions indicate compliance certifications are a sales-cycle requirement" -> number 13 matches no stored count
  - `tandemhealth.ai`: "Velocity of 70 with 76 open roles points to rapid scaling that manual compliance processes cannot sustain" -> number 70 matches no stored count

## Judgement-call labels

These gold rows were close calls resolved toward the lower label; a human reviewer should look at them first:

- `sitecore.com` (tuning) = **warm**: Dedicated data-protection operations role but no corroborating compliance owner; torn hot/warm so lower
- `apify.com` (tuning) = **warm**: Security engineer supports SOC 2 and ISO 27001 but a GRC tool (Vanta) is already in use; torn hot/warm so lower
- `docplanner.com` (tuning) = **warm**: Two platform security postings (same role) name ISO27001/C5/SOC2 as standards to meet; torn so lower

## Limitations

- Gold labels come from the same model family that scores accounts; shared blind spots will not show up here.
- 40 labelled accounts, 15 held out: confidence intervals are wide. Treat F1 differences below ~0.1 as noise.
- Evidence is a snapshot of public job posts; tiers are about *current* public signals, not purchase intent.
- The hot-rate constraint used the features (not labels) of all 100 accounts, including held-out ones.
