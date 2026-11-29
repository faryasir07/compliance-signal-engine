# Labeling guidelines (gold set)

These rules were written **before** any rules score, LLM score or tier was looked at for the sample. They define
what a "correct" answer is; the scorers are then measured against labels produced from these rules.

## The question

> You sell compliance automation (ISO 27001, SOC 2, TISAX, GDPR; also NIS2 / DORA readiness) to European
> SMB and mid-market companies. Looking only at the public evidence, **should a rep contact this company
> this week?**

Label every account `hot`, `warm` or `cold`. Use only the evidence in the row (and the linked job posts if you
want to check context). Do not use brand fame, funding news or anything you "just know" about the company.

## Labels

**hot**: an active compliance programme is visible *and* corroborated *and* the company is a plausible buyer.

- Needs at least one **programme-level signal**: a job whose purpose is to own, build, run or audit
  certification/compliance work for a named framework (e.g. "drive our ISO 27001 recertification",
  "support SOC 2 Type II audits", "build the compliance programme"), or a dedicated GRC / compliance /
  security-compliance / DPO role.
- Plus at least one **corroborating signal**: a second relevant role, a second framework, or a framework named
  in a security role's own requirements.
- And the company is not obviously a very large enterprise with a mature in-house GRC organisation
  (see "size" below).

**warm**: a real but partial signal; worth nurturing or a short qualification call.

- One programme-level signal with no corroboration; or
- security hiring (engineer, CISO, security lead) with no compliance framework named; or
- a framework named only as a requirement inside an otherwise unrelated role; or
- a binding regulation (DORA, NIS2, TISAX) named in a relevant role but no programme owner visible; or
- strong signals at a very large company (long cycle, likely displacement of in-house tooling).

**cold**: nothing a rep could act on.

- No framework mentions and no security/compliance roles; or
- only incidental text: GDPR / "data protection" in generic sales, marketing, legal or support postings,
  privacy notices, boilerplate; or
- evidence that is about something else (e.g. "DORA metrics" in DevOps roles; "procurement" as the job itself).

## Rules of thumb

1. **Count roles, not mentions.** One posting that repeats a framework five times is one signal.
2. **Boilerplate does not count.** Equal-opportunity or privacy-notice text that names GDPR is not a signal.
3. **Procurement, purchasing and finance roles are not security buying signals**, even when they talk about
   "vendor assessments" or "security questionnaires". Those words describe *their* buyers, not a compliance need.
4. **Sales text is not demand.** "Our enterprise customers require SOC 2" in a sales-role description says the company
   *has* the badge or sells to people who ask; it is weak evidence of an *in-flight* programme.
5. **Size.** Roughly 300+ open roles suggests a large organisation with an established GRC function: cap such
   accounts at `warm` unless the evidence is exceptional (several distinct, current programme-level roles).
6. **Trust page / security.txt.** Presence hints at existing maturity; absence alone is never a reason to go up.
7. **Stale evidence.** Quoted snippets can come from postings that have since closed; prefer evidence that names
   an owner or an outcome over a vague mention.
8. **When torn, pick the lower label** and say why in the note.

## Worked examples (synthetic)

| Evidence | Label | Why |
|---|---|---|
| "Compliance Manager" posting: lead our ISO 27001 certification and SOC 2 Type II audit; also "Security Engineer" mentioning SOC 2; 60 open roles | hot | programme owner + second corroborating role, SMB-sized |
| One "Security Engineer" role, no framework named, 40 open roles | warm | security hiring only |
| Sales posting: "customers expect SOC 2"; no security/compliance roles | cold | sales text, no programme |
| "Head of GRC" plus ISO 27001, SOC 2, DORA roles, 900 open roles | warm | real programme but very large organisation |
| DevOps role mentioning "DORA metrics" and "GDPR-compliant logging" in passing | cold | unrelated acronym, incidental mention |
| "Data Protection Officer" role, GDPR only, 35 open roles | warm | dedicated role, single framework, no corroboration |

## How to label

1. Open `to_review.csv` in Excel (or any editor). Do **not** open `reports/`, the database, `split.csv` or anything else in the repo
   that carries scores or tiers until you are done: the point is an independent label.
2. Fill `my_label` with exactly `hot`, `warm` or `cold`, and `my_note` with a short reason (one line is fine).
3. Save as CSV (UTF-8) and tell Claude. The labels in `my_label` become the gold standard.

## Files

| File | Purpose |
|---|---|
| `to_review.csv` | blind review sheet: evidence only, no scores, tiers or draft labels |
| `split.csv` | tuning / held-out assignment, fixed seed, written before labelling |
| `gold.csv` | final labels (your labels) plus split; created after review |
| `report.md` | metrics, with the held-out rows marked, agreement (Cohen's kappa) and disagreements |
