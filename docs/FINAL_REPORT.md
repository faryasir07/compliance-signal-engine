# Final report: compliance-signal-engine v1.0.0

A public-signal GTM system for EU compliance software: job-board APIs, signals, explainable scoring, CRM sync, alerts, an internal API, a dashboard, a queue, a warehouse and a security layer.

## What was built and verified

| Area | State | Evidence |
|---|---|---|
| Collection | 4 ATS adapters, 100 verified seed companies, polite client (retries, pacing, robots, SSRF guard) | `scripts/verify_seeds.py`, real-network run: 12 enrichment targets, 0 failures |
| Scoring | Rules (tuned) + Claude chain, trend guard, fact-check on every LLM reason | `evals/report.md`; 66% of live Claude reasons supported (54 of 161 dropped) |
| Change detection | Run-over-run snapshots; "velocity" only with two snapshots | `changes.py`, tests |
| CRM | LocalCRM and HubSpot v3 | **Live**: 100 companies created, 0 failed, re-run skipped 100, `--force` on 3 updated with no duplicates |
| Alerts | Markdown and Slack | **Live**: test message and hot report (15 hot) delivered |
| Queue | Postgres `SKIP LOCKED`, leases, DLQ, scheduler | tests, Docker run |
| Scale | 1,000 synthetic accounts, staged | score 3,929 to 988 SQL statements; alert 1,032 to 20; API connection churn 104 to 0 |
| Security | API keys, signed sessions, CSRF, Host allow-list, SSRF guard, bandit/pip-audit in CI | two security reviews, 16 findings fixed or documented |
| Quality | ~419 tests, 97% coverage, ruff, mypy, bandit, pip-audit, pre-commit, CI green | CI runs on every push |

## Caveats to say out loud

- **Gold labels were written by Claude, not a human.** A second blind Claude instance agreed on 39 of 40 (kappa 0.96), but it is the same model family. The held-out split is not clean (I read it more than once and wrote some extraction rules after seeing it). Treat the 0.94 held-out macro-F1 as consistency with the guidelines, not accuracy on unseen accounts. A human labelling pass is the next step.
- Job-post text is a proxy for intent; it misses companies that buy compliance tooling without hiring for it.
- Known limits: no TLS in the app, per-process rate limiters, a DNS-rebinding window in the SSRF guard (SECURITY.md).
- The Slack sink does not surface delivery failures to the CLI.
- During setup a Slack webhook URL appeared in a screenshot and was rotated. No secrets are in the repository; `.env` is git-ignored.
- Timings on the dev machine vary up to 2x, so scale numbers are SQL statement counts and medians.

## Resume bullets

Pick the set for the role. Every number below is measured in this repo; keep the caveats above if asked.

**GTM Engineering**
- Built an end-to-end public-signal pipeline that turns job-board data from 100 EU SaaS/fintech/automotive accounts into a ranked, evidence-linked list of compliance buyers (ISO 27001, SOC 2, TISAX, NIS2, DORA), synced idempotently to HubSpot (100 companies, 0 failures, zero duplicates on re-runs) and to Slack alerts with "why call today" reasons.
- Recalibrated scoring against a labelled set: hot share 30% to 19% and enterprise-language false positives from 879 to 47, with a fact-check that drops any LLM reason not backed by stored evidence (66% kept).
- Designed it GDPR-first: only official ATS APIs and robots-respecting fetches, roles instead of people, no personal data stored.

**Backend Engineering**
- Designed a FastAPI + SQLAlchemy 2 + Alembic service with a Postgres `SKIP LOCKED` job queue (leases, heartbeats, DLQ, scheduler), HMAC-signed webhooks, request-id logging and Prometheus/Grafana monitoring; ~419 tests at 97% coverage with CI gating.
- Load-tested at 10x (1,000 accounts) and removed N+1 queries: score stage 3,929 to 988 SQL statements, alert report 1,032 to 20, and API connection churn 104 to 0 by sizing the pool to the thread pool.
- Hardened the service: hashed API keys with scopes, derived session/CSRF keys, SSRF-guarded outbound client with redirect-hop vetting, secure-default refusals, bandit and pip-audit in CI; ran two security reviews and fixed 16 findings.

**Data Engineering**
- Built idempotent ingestion with content-hash signals, input-hash score skipping and run-over-run snapshots for change detection; schema managed only through Alembic migrations on Postgres 16.
- Added a DuckDB analytics warehouse with atomic refresh, named views, a read-only guarded SQL endpoint, and a test that guarantees no free text or personal data is exported.
- Built an evaluation harness (precision/recall/F1, Cohen's kappa, tuning vs held-out split) and a scale benchmark with deterministic query-count reporting.

**AI Engineer**
- Built a provider fallback chain (Anthropic API, Claude Code CLI, deterministic rules) with cache-by-input-hash, and a fact-checker that verifies every generated reason against stored facts; unsupported reasons are dropped (live: 54 of 161) and the chain falls back safely.
- Added cited account briefs where every claim must reference a stored evidence ID, verified by a citation checker before rendering; model output is treated as untrusted and rendered with autoescaping.
- Evaluated honestly: tuned only on a 25-row split, measured Claude vs rules on held-out (0.88 vs 0.94 macro-F1), and documented that labels were model-authored and the held-out set is not clean.

## 2-minute demo script

Setup once: `docker compose up -d --build`, `cse init-env` (first time), `cse apikey create demo`, run `cse run` beforehand so data exists.

| Time | Show | Say |
|---|---|---|
| 0:00 | README top and the Mermaid diagram | "Compliance software is bought when a company is forced to prove security maturity. Those moments leave public traces, mostly hiring. This turns them into a ranked call list." |
| 0:20 | `cse status`, then `/ui/` dashboard sorted by score | "100 EU companies, official ATS APIs only, roles not people. 15 are hot." |
| 0:40 | Open a hot account: reasons, evidence links, change vs last run | "Every reason is checked against stored facts, and 'velocity' only appears with two snapshots." |
| 1:00 | `cse sync --dry-run`, then HubSpot companies list with the CSE fields | "Idempotent HubSpot sync: 100 companies, re-runs create nothing." |
| 1:20 | Slack channel with the alert | "Sales gets 'why call today' with links." |
| 1:35 | `docs/SCALING.md` table and `evals/report.md` caveats | "10x tested; I found and fixed N+1 queries. Labels were model-written, and I say so." |
| 1:50 | `SECURITY.md` and green CI | "Auth, SSRF guard, bandit and pip-audit in CI. Limits are documented." |

Tip: record with a screen recorder and save as `docs/demo.gif` (then remove the "placeholder" note in the README).

## Before making the repository public

1. **Git author:** all 20 commits carry the Gmail address as author. Decide: keep it, or rewrite history to a GitHub noreply address (`<id>+faryasir07@users.noreply.github.com`) before publishing.
2. **Secrets scan:** run a secret scanner over history (`gitleaks detect` or similar); `.env` and `ops/prometheus/metrics.token` must stay untracked.
3. Enable **private vulnerability reporting** (Settings, Security) so SECURITY.md's contact route works.
4. Confirm the Dependabot and CI badges, and that `.vscode/` is still ignored.
5. Optional: complete a human labelling pass on `evals/to_review.csv` and update the evaluation numbers.
