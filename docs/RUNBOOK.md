# Runbook

For whoever is on call. Commands assume the repo root and an activated `.venv`; with Docker use `docker compose exec api ...`.

## Where to look first

| Question | Command or place |
|---|---|
| Is it up? | `GET /health`; `docker compose ps` |
| What did the last run do? | `cse status` (runs table: status, counts, errors) |
| What is queued, running, dead? | `cse queue`; `cse dlq` |
| Why did a score change? | `cse changes` and the account page in `/ui` |
| Logs | JSON on stdout; filter by `run_id` or `request_id`; secrets and webhook URLs are redacted |
| Metrics | `/metrics` (needs the metrics token), Grafana dashboard, Prometheus alert rules in `ops/prometheus/` |

## Common incidents

**A run is `partial`.** One or more boards failed (an ATS outage or a company removed its board). Failures are isolated per account, so the rest succeeded. `cse status` lists the failing accounts; re-run `cse collect` later. If an account fails for days, check its board URL with `scripts/verify_seeds.py`.

**Jobs are in the dead-letter queue.** `cse dlq` shows the error. Fix the cause, then `cse dlq --requeue ID`. Jobs are idempotent, so requeueing is safe.

**A worker died mid-job.** Its lease expires and another worker claims the job; nothing to do. If many leases expire, the workers are starved or the database is slow; check `/metrics` queue depth.

**HubSpot sync fails.** Run `cse integrations check` (read-only). 401/403: the key or its scopes changed (needs `crm.objects.companies.read/write`; the `crm.schemas.companies.*` scopes are only needed to create the four `cse_*` properties). 429s are retried automatically. After fixing, `cse sync --dry-run`, then `cse sync --yes`; already-synced accounts are skipped.

**Slack alert is missing.** The CLI reports a Slack sink as used even if Slack rejected the message. Test directly with `cse integrations check --slack-test`. Slack deletes a webhook if its channel or app is removed; make a new one, update `.env`, restart.

**The model returned unsupported reasons.** Expected: they are dropped by the fact-check and, if none survive, the rules scorer answers. A low "supported" rate over many runs means the prompt or extraction changed; run `cse eval` and compare with `evals/report.md`.

**Scores look wrong after a rules change.** Rules scores are keyed by `rules_version`; bumping it re-scores everything. Evaluate on the tuning split only (`scripts/tune_rules.py`); do not tune against the held-out rows.

**Dashboard login fails.** Keys are revocable; `cse apikey list`. A rate limiter locks a bucket for a minute after five bad sign-ins. Behind a proxy, set `--trust-proxy` and `CSE_ALLOWED_HOSTS`.

## Routine tasks

- Daily: the scheduler enqueues collect, score, sync, alert and warehouse refresh. `daily.yml` in GitHub Actions runs rules-only on SQLite with HubSpot disabled and posts to Slack only if the `SLACK_WEBHOOK_URL` repository secret is set.
- Weekly: look at the dead-letter queue and the Grafana error panels.
- Monthly: test a database restore (`docs/DEPLOYMENT.md`), rotate any key a person left with, review Dependabot PRs.

## Safety rules

- Never paste tokens or webhook URLs into chat, tickets, screenshots or commits. If one leaks, rotate it at the provider and update `.env`.
- Do not widen the SSRF guard, add public paths, or log raw URLs. See `SECURITY.md` and the ADRs.
