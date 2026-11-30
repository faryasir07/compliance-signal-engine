# compliance-signal-engine (`cse`)

Work sample for Secfix's GTM Engineering team (ISO 27001 / SOC 2 / TISAX / GDPR automation for EU SMBs).
Public-signal pipeline: job-board APIs -> signals -> score -> CRM sync -> alerts, plus an internal API.

## Session protocol
1. Read this file and PROGRESS.md first. Continue from the next unchecked item.
2. After every phase: run tests, update PROGRESS.md, `git commit`, send one status line.
3. Milestone A ends with a REPORT and a WAIT for the user to say "continue". Do not start Milestone B before that.
4. Be efficient: focused code, no long explorations. Never leave a phase half-working.

## Hard rules
- No secrets in the repo (.env is ignored; `.env.example` has placeholders).
- Data ethics: only public, permitted sources (official ATS job-board APIs; robots.txt-respecting GETs of
  `/.well-known/security.txt`, `/trust`, `/security`). No LinkedIn, no logged-in scraping.
  Contacts are ROLES only. Never store personal names/emails (the webhook model has no such fields and redacts free text).
- Environment: Windows 11 + PowerShell, Python 3.12, `.venv`. No ANTHROPIC_API_KEY / HUBSPOT_TOKEN / SLACK_WEBHOOK_URL
  by default -> local fallbacks (ClaudeCodeScorer via `claude -p`, LocalCRM, MarkdownReport).

## Architecture (src/cse)
- `config.py` pydantic-settings | `logging.py` structlog JSON (run_id/request_id) | `db.py` engine + alembic helpers
- `models.py` SQLAlchemy 2 typed | `repositories.py` all SQL | `migrations/` Alembic (schema is created ONLY via Alembic)
- `http.py` PoliteClient (retries+jitter, Retry-After, per-host pacing/concurrency, robots.txt)
- `adapters/` Greenhouse/Lever/Ashby/Personio | `extraction.py` signals | `enrichment.py` security.txt/trust page
- `dedup.py` domain + rapidfuzz | `committee.py` role inference
- `scoring/` base, rules (explainable weights), llm (ClaudeCode CLI + Anthropic API), chain (fallback)
- `crm/` LocalCRM, HubSpotCRM (v3) | `alerts/` MarkdownReport, SlackWebhook
- `brief/` evidence index + writers (deterministic / Claude) + citation `verifier` + safe `render`; `services/brief.py`; `privacy.py` PII redaction
- `auth.py` API keys (hashed), scopes, signed sessions, secure-default checks; `api/authn.py` AuthMiddleware; `cse apikey`, `cse init-env`
- `web/` Jinja2 + HTMX dashboard under /ui (routes, security: CSRF/headers, templates, vendored htmx); `Feedback` rows = human labels (`cse feedback`, `cse eval --feedback`)
- `bench/` synthetic fleet + in-process fake ATS + staged scale runner (`cse bench`); results in `docs/SCALING.md`
- `warehouse/` DuckDB export (atomic swap, no PII), views, guarded read-only SQL; `cse warehouse ...`
- `metrics.py` Prometheus registry (bounded labels only) + `DbStateCollector`; `ops/` prometheus, alert rules, grafana dashboard
- `evals.py` gold-set metrics (P/R/F1, Cohen's kappa); `scoring/factcheck.py` every LLM reason must match stored facts; `evals/` gold set + report
- `changes.py` pure snapshot diff (`compute_delta`, `Delta.facts()`); snapshots via `SnapshotRepo`; `scoring/guards.py` trend guard
- `jobs/` store (all queue SQL, SKIP LOCKED claim, DLQ, schedules), worker (lease+heartbeat), scheduler, handlers
- `services/` seed, collect, score, sync, alerting, leads (inbound routing), pipeline (orchestrates + runs table)
- `api/` FastAPI app (request-id middleware, error envelope, HMAC webhook, rate limiter) | `cli.py` typer

## Delegation policy (see `.claude/agents/repo-supervisor.md`)
Main session = repo supervisor (code, DB, commits). Use <= 3 background subagents for: independent labelling, read-only diff review, bulk lookups. Never for migrations, tuning decisions, DB writes. Verify findings before acting.

## Conventions
- Typed code, small modules, repository + service layers. Services take a `Session`; only the CLI/API own transactions.
- Async only for network I/O; services call `asyncio.run` at the boundary. DB access is sync.
- Idempotency everywhere: signals keyed by `content_hash`, scores skipped by `input_hash`, CRM by `external_id`.
- Tests make no network calls (respx, mock subprocess). SQLite for tests; Postgres 16 via docker-compose by default.

## Commands (PowerShell)
```
.\.venv\Scripts\Activate.ps1
pytest --cov                       # tests + coverage (CI gate: 80%)
ruff check src tests; ruff format src tests; mypy src
cse integrations check [--slack-test] | sync [--dry-run|--limit N|--yes] | seed | collect | score --llm-top 20 | sync | alert | run | status | serve | db-upgrade
cse brief DOMAIN [--llm] | worker --metrics-port 9102 | eval [--split held_out] [--scorer rules|claude_code] | score --llm-gold-split held_out
cse enqueue | worker [--scheduler] | scheduler | schedule NAME | queue | dlq [--requeue ID]
docker compose up -d postgres      # then set CSE_DATABASE_URL=postgresql+psycopg://cse:cse@localhost:5432/cse
```
Env vars: see `.env.example`. Default DB if unset: `sqlite:///./cse.db`.

## Gotchas
- Auth is on by default (`CSE_AUTH_REQUIRED`): new endpoints get a scope in `auth.required_scope` (default `read`); never add a public path casually. Keep the Host allow-list and CSRF checks (guards run BEFORE account lookups), no inline script/style (CSP), never render untrusted text with `|safe`.
- Secrets: sessions/CSRF use `auth.session_key/csrf_key` (derived), never the raw webhook secret. All outbound HTTP goes through `PoliteClient.request` (SSRF guard + manual redirects); do not use bare httpx for external URLs. Untrusted XML only via `defusedxml`.
- Package data: new template/static file types must be listed in `[tool.setuptools.package-data]`, or the Docker image silently loses them.
- Bulk-load, don't loop: use `SignalRepo.for_accounts`, `SnapshotRepo.deltas`, `CrmSyncRepo.for_target`, `AccountRepo.latest_scores` instead of per-account queries (the scale test counts SQL statements per stage).
- `make_engine` pool is 20+20 on purpose (FastAPI thread pool); the default 5+10 caused connection churn.
- Warehouse never receives free text/payloads/snippets; add columns deliberately and keep `tests/test_warehouse.py::test_no_free_text...` green.
- Metric labels must stay bounded: never label by domain, account id, job id or free text.
- Eval integrity: tune ONLY on `evals/gold.csv` rows with split=tuning (`scripts/tune_rules.py`); look at held_out once. Gold labels are Claude-drafted (no human review) - say so wherever metrics are quoted.
- Signals are re-synced to the live board on every collect (`SignalRepo.replace_current`); history lives in `account_snapshots`.
- NEVER call something "velocity/momentum/surge/growth" unless two snapshots back it (`ScoringInput.change.history`); `job_count` is a level.
- Write files without BOM (PowerShell 5 `Set-Content -Encoding utf8` adds one; use the Write tool or .NET).
- `from __future__ import annotations` + FastAPI: dependency aliases must live at module level, not inside `create_app`.
- DORA regex must not match "DORA metrics" (DevOps) - covered by a test.
- Seeds were verified by `scripts/verify_seeds.py` (probes public ATS endpoints; candidates in `scripts/candidates.csv`).
