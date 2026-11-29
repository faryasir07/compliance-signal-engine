Built as a work sample for Secfix's GTM Engineering team.

# compliance-signal-engine (`cse`)

A small, production-minded GTM data system: it watches **public** signals from European B2B companies, works out which
ones are likely to need compliance automation *right now* (ISO 27001, SOC 2, TISAX, GDPR, NIS2, DORA), scores them with an
explainable model, syncs them to a CRM and tells sales *why to call today*.

> Demo GIF: `docs/demo.gif` (placeholder, recorded with the commands in the runbook)

## The problem

Compliance software is bought when a company is *forced* to prove security maturity: an enterprise customer sends a
security questionnaire, a regulation (DORA, NIS2) lands, an auditor is booked. Those moments leave public traces. The most
reliable one is **hiring**: a company that posts a "Head of GRC" job mentioning SOC 2 and ISO 27001 is building a programme
today. Reps cannot read hundreds of job boards, so the signal never reaches them. This repo turns it into a ranked,
CRM-synced list with evidence links.

## What it does

1. **Seed**: `seeds/companies.csv`, 100 European SaaS / fintech / healthtech / automotive companies, each verified to expose a
   public Greenhouse, Lever, Ashby or Personio board (`scripts/verify_seeds.py`).
2. **Collect**: official ATS APIs only, one adapter per ATS; failures are isolated per account.
3. **Extract signals**: framework mentions (ISO 27001, SOC 2, TISAX, GDPR/DSGVO, NIS2, DORA), security/compliance hiring,
   enterprise-procurement language, hiring volume. Enrich with `has_security_txt` / `has_trust_page`.
4. **Clean + dedupe**: domain normalisation + `rapidfuzz` name matching, idempotent upserts, role-based buying committee.
5. **Score**: provider fallback chain `Anthropic API -> Claude Code CLI -> deterministic rules`; unchanged accounts are skipped
   by `input_hash`; the scorer used is stored with every score.
6. **Sync**: `LocalCRM` (Postgres) by default, `HubSpotCRM` (CRM v3, idempotent, batched, 429-aware) when `HUBSPOT_TOKEN` is set.
7. **Alert**: Markdown "why call today" report by default, Slack when `SLACK_WEBHOOK_URL` is set, plus failure alerts.
8. **Serve**: FastAPI internal API and an HMAC-signed inbound-lead webhook with region-based routing.

## Architecture

```mermaid
flowchart LR
  subgraph Sources[Public sources only]
    GH[Greenhouse] --- LV[Lever] --- AB[Ashby] --- PE[Personio]
    WK["/.well-known/security.txt<br/>/trust /security"]
  end
  Sources -->|PoliteClient: retries, Retry-After,<br/>rate limits, robots.txt| COL[collect]
  COL --> EXT[extract signals<br/>+ enrich + dedupe]
  EXT --> DB[(Postgres 16<br/>accounts, signals, scores,<br/>contacts, crm_sync, runs)]
  DB --> SC{Scorer chain}
  SC -->|1| AP[Anthropic API]
  SC -->|2| CC[Claude Code CLI]
  SC -->|3| RU[Rules]
  SC --> DB
  DB --> CRM[CRM sync<br/>LocalCRM / HubSpot]
  DB --> AL[Alerts<br/>Markdown / Slack / failure]
  DB --> API[FastAPI<br/>/accounts /runs /health]
  WH[Inbound lead webhook<br/>HMAC + rate limit] --> API
  API --> DB
  CLI[cse CLI / GitHub Actions cron] --> COL
```

## Real run (100 seeded companies)

Measured on Postgres 16, 2026-11-29, `cse run --llm-top 20`, no API keys (Claude Pro login only):

| Metric | Result |
|---|---|
| Companies seeded (verified public boards) | 100 (47 Greenhouse, 44 Ashby, 5 Personio, 4 Lever) |
| Collected / failed | 100 / 0 |
| Open job posts analysed | 6,445 |
| Signals stored | 1,692 (414 framework mentions, 231 security-hiring, 879 enterprise-language, 168 hiring-volume) |
| Accounts mentioning a framework | GDPR 41, ISO 27001 34, SOC 2 30, DORA 23, NIS2 9, TISAX 2 |
| `security.txt` present / trust page present | 48 / 36 of 100 |
| Tiers (latest score) | 29 hot, 22 warm, 49 cold |
| Scorer mix | Claude Code CLI: 20 accounts, 0 fallbacks; rules: the rest |
| Mean score on those 20 accounts | rules 92.2 vs Claude 79.6 |
| Role-based committee rows | 502 (no personal data) |
| HTTP | 544 requests, 60 retries, 75 HTTP 429s absorbed, 0 hard failures |
| CRM sync | 100 synced to LocalCRM, 0 failed |
| Immediate re-run (idempotency check) | 0 new signals, 0 accounts re-scored, 0 LLM calls, 0 CRM writes (100/100 skipped as unchanged) |
| Wall time | 5 min 59 s (collection ~1 min; the rest is ~16 s per Claude call) |

Honest read: the hand-set rules saturate (the mean rules score on the top 20 is 92.2), which is exactly why
Milestone B adds a labelled evaluation harness.

## Sample alert

See [`reports/sample_alert.md`](reports/sample_alert.md), a real output. Excerpt:

> ### 1. Ebury (`ebury.com`) - score 88 (hot)
> *GB / Fintech* · frameworks: ISO 27001, SOC 2, GDPR, DORA, NIS2
> 
> **Why call today**
> - DORA (9 mentions) is a binding EU fintech regulation with a 2025 deadline, signalling active remediation programme
> - ISO 27001 (8) and SOC 2 (7) co-appear, indicating multi-framework audit burden that automation directly reduces
> - Two open Senior Internal Audit Manager – IT & Information Security roles signal scale-up of assurance function
> - Active hiring of Compliance Officer, Information Security Manager, and Senior Cloud Security Specialist confirms funded, in-flight compliance build-out
> - High hiring velocity (170) across 171 open roles points to rapid growth requiring scalable compliance infrastructure
> 
> **Evidence**
> - [SOC 2: "…of cloud environments with regulatory and compliance requirements (e.g., GDPR, SOC 2, PCI DSS, ISO 27001), wo"](https://job-boards.eu.greenhouse.io/ebury/jobs/5047700101)
> - [GDPR: "…alignment of cloud environments with regulatory and compliance requirements (e.g., GDPR, SOC 2, PCI DSS, ISO "](https://job-boards.eu.greenhouse.io/ebury/jobs/5047700101)
> - [ISO 27001: "…environments with regulatory and compliance requirements (e.g., GDPR, SOC 2, PCI DSS, ISO 27001), working wit"](https://job-boards.eu.greenhouse.io/ebury/jobs/5032674101)
> 
> **Next action:** Engage the Information Security Manager or Head of Compliance with a DORA-readiness briefing that maps overlapping ISO 27001 and SOC 2 controls to demonstrate immediate audit-effort reduction.

## Reliability features

| Concern | What is implemented |
|---|---|
| Retries | exponential backoff with jitter, retryable on 429/5xx/timeouts/network errors |
| Rate limits | `Retry-After` honoured; per-host minimum interval + bounded concurrency; descriptive User-Agent |
| Failure isolation | one failing account never fails the run: status `partial`, errors recorded in `runs.errors` |
| Idempotency | signals keyed by `content_hash`, scores by `input_hash`, CRM by `external_id`; re-runs create nothing new |
| Scoring fallback | API -> Claude Code (timeout, strict JSON validation, one retry) -> rules; never blocks the pipeline |
| Observability | structlog JSON logs carrying `run_id` / `request_id`; `runs` table with counts and errors; `/health` with DB check |
| Alerting | failure alert on a failed run or collection error rate >= 25% (Markdown + Slack) |
| API | consistent JSON error envelope, request IDs, HMAC verification (constant-time), sliding-window rate limiter (429 + Retry-After) |
| Schema | Alembic only; constraints (unique domain, `UNIQUE(account_id, role)`, score `CHECK 0..100`) and indexes |

## Change detection ("why now")

A job post tells you what a company *is* doing; a **change** tells you why to call *today*. Every collection stores an
`account_snapshots` row (open roles, security-role titles, per-framework post counts, trust page / security.txt).
`cse.changes.compute_delta` diffs the two newest snapshots: new security/compliance roles, frameworks newly mentioned
or growing, a trust page appearing, and a *material* change in open roles (>= 5 and >= 10%).

- **No claim without data.** With fewer than two snapshots there is no trend information: the rules scorer awards no
  change points, the LLM prompt says so, and a guard (`scoring/guards.py`) drops any reason or next action that says
  *velocity, momentum, surge, accelerating, rapid growth...*. If an LLM answers with nothing but trend claims the chain
  falls back to the next scorer. The alert builder applies the same filter to reasons stored by older runs.
- **Honest naming.** The old "hiring velocity" signal was an open-role *level*; it is now `hiring_volume`. Open-role
  change is reported as a net delta over a stated window ("Open roles 50 -> 64 (+14) over 7.0 days"), never as "velocity".
- **Stable hashes.** `input_hash` ignores the history flag and window length, so merely taking a second snapshot never
  triggers a re-score or an LLM call; only a real change does.
- **Surfaces.** "What changed" in each alert item, a "Changed since the previous snapshot" section, `cse changes`, and
  `GET /accounts/{domain}/changes`. The daily GitHub workflow caches its SQLite file so snapshots accumulate.

## Job queue, worker and scheduler

Runs no longer have to live inside a web request or a cron shell: a small durable queue in Postgres (`jobs`, `schedules`)
drives them. No broker to operate.

| Concern | Behaviour |
|---|---|
| Claiming | `SELECT ... FOR UPDATE SKIP LOCKED` + conditional `UPDATE`; N workers never take the same job (proved with 4 OS processes x 200 jobs on Postgres 16: every job ran exactly once) |
| Retries | exponential backoff (30 s base, 1 h cap, +/-25% jitter), `max_attempts` per job |
| Dead-letter queue | exhausted or permanently-failed jobs go to status `dead`; `cse dlq` lists them, `cse dlq --requeue ID` replays one |
| Crash safety | leases + heartbeat thread; a job whose worker died is reaped and counted as a failed attempt; a late result from a zombie worker is discarded |
| De-duplication | `active_key` is UNIQUE while a job is queued/running, so a double-click or overlapping schedule cannot queue a second pipeline run |
| Scheduler | interval schedules, one job per slot, no catch-up burst after downtime, safe with several scheduler replicas |
| Shutdown | SIGTERM/SIGINT finish the current job, then exit |

```powershell
cse enqueue --rules-only          # queue a pipeline run (deduplicated)
cse schedule nightly --every-minutes 1440 --rules-only
cse worker --scheduler            # worker + scheduler in one process; or `cse worker` / `cse scheduler` separately
cse queue; cse dlq                # depth, schedules, dead letters (also GET /queue, /queue/dead)
docker compose up --scale worker=3
```

## Data ethics (GDPR by design)

- **Public, permitted sources only.** Official job-board APIs, plus `robots.txt`-respecting GETs of
  `/.well-known/security.txt`, `/trust` and `/security`. No LinkedIn, no logged-in scraping, no purchased lists.
- **Roles, not people.** The `contacts` table holds buying-committee *roles* ("Head of Security / CISO") and personas.
  It has no name, email or profile-URL columns, so personal data cannot be stored by accident.
- **Inbound leads are minimised.** The webhook model accepts company, country, headcount, job-title and a message;
  unknown fields (names, emails) are dropped and emails/phone numbers inside free text are redacted before persistence.
- **Polite by default.** Identifiable User-Agent, per-host throttling, backoff, robots.txt checked before every non-API GET;
  if `robots.txt` cannot be read, the page is treated as off-limits and reported as *unknown*, never as *absent*.
- Evidence links point to the company's own public job posting so every claim is verifiable.

## Quickstart (PowerShell)

```powershell
python -m venv .venv; .\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
Copy-Item .env.example .env            # defaults work: SQLite, local CRM, Markdown report

cse run --rules-only                   # seed -> collect -> score -> sync -> alert  (~1 min, no API keys)
cse run --llm-top 20                   # additionally score the top 20 with the Claude Code CLI
cse serve                              # http://127.0.0.1:8000/docs

# Postgres 16 instead of SQLite
docker compose up -d postgres
$env:CSE_DATABASE_URL = "postgresql+psycopg://cse:cse@localhost:5432/cse"
cse run --rules-only

# everything in containers
docker compose up --build
```

Test the webhook:

```powershell
$body = '{"company_domain":"adyen.com","country":"NL","role":"CISO","message":"We need SOC 2"}'
$sig  = "sha256=" + ((New-Object Security.Cryptography.HMACSHA256 (,[Text.Encoding]::UTF8.GetBytes("change-me"))).ComputeHash([Text.Encoding]::UTF8.GetBytes($body)) | ForEach-Object { $_.ToString("x2") }) -join ""
Invoke-RestMethod -Method Post http://127.0.0.1:8000/webhooks/inbound-lead -Body $body -ContentType application/json -Headers @{ "X-Signature-256" = $sig }
```

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `CSE_DATABASE_URL` | `sqlite:///./cse.db` | `postgresql+psycopg://...` for Postgres |
| `CSE_WEBHOOK_SECRET` | `dev-secret` | HMAC key for `POST /webhooks/inbound-lead` |
| `CSE_USER_AGENT` | project UA | sent on every request |
| `CSE_SCORER` | `auto` | `rules` forces the deterministic scorer |
| `CSE_LLM_TOP_N` | `20` | accounts sent through the LLM chain |
| `ANTHROPIC_API_KEY` | empty | enables `AnthropicAPIScorer` |
| `HUBSPOT_TOKEN` | empty | enables `HubSpotCRM` (private-app token, `crm.objects.companies.*` + `crm.schemas.companies.write`) |
| `SLACK_WEBHOOK_URL` | empty | enables the Slack sink |
| `CSE_ERROR_RATE_ALERT` | `0.25` | collection error rate that triggers a failure alert |

## Project layout

```
src/cse/  adapters/ scoring/ crm/ alerts/ services/ api/ migrations/  + cli.py, http.py, extraction.py ...
tests/    no-network tests (respx, mocked subprocess)      seeds/  verified companies
scripts/  verify_seeds.py (one-off seed discovery)          .github/workflows/  ci.yml, daily.yml
```

## Limitations (honest)

- Job-post text is a *proxy* for intent. It is strong for "building a programme now" and weak for companies that buy
  compliance tooling without hiring for it.
- The rules weights are hand-set; Milestone B replaces guesswork with an evaluation harness.
- The webhook rate limiter is per-process (fine for one API replica; a shared limiter would need Redis or a DB table).
- Queue workers share Postgres only; there is no separate broker by design (see "Job queue").

## Built with Claude Code

Designed and implemented with Claude Code. Claude also acts as one of the runtime scoring providers through the
`claude -p` CLI, so the project works with a Claude Pro login and no API key.
