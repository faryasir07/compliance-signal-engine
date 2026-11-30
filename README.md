Built as a work sample for Secfix's GTM Engineering team.

# compliance-signal-engine (`cse`)

A small, production-minded GTM data system: it watches **public** signals from European B2B companies, works out which
ones are likely to need compliance automation *right now* (ISO 27001, SOC 2, TISAX, GDPR, NIS2, DORA), scores them with an
explainable model, syncs them to a CRM and tells sales *why to call today*.

> Demo GIF: `docs/demo.gif` (placeholder; the 2-minute script is in [docs/FINAL_REPORT.md](docs/FINAL_REPORT.md))

**Docs:** [Deployment](docs/DEPLOYMENT.md) | [Runbook](docs/RUNBOOK.md) | [Decisions (ADRs)](docs/adr/README.md) | [Security policy](SECURITY.md) | [Scale test](docs/SCALING.md) | [Evaluation](evals/report.md) | [Final report](docs/FINAL_REPORT.md)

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

## Real run (100 seeded companies, Milestone A baseline)

The first end-to-end run, before change detection and the evaluation work below. Measured on Postgres 16, 2026-11-29, `cse run --llm-top 20`, no API keys (Claude Pro login only):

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

Honest read: the hand-set rules saturated (30% hot), which is why the evaluation harness below exists.

## Sample alert

See [`reports/sample_alert.md`](reports/sample_alert.md), a real output from the B3 run. Every Claude-written reason in it was
verified against stored signals (`python scripts/check_alert.py`: 58 of 58 reasons supported, no trend claims). Excerpt:

> ### 1. Ledger (`ledger.com`) - score 84 (hot)
> *FR / Fintech* · frameworks: ISO 27001, SOC 2, DORA, NIS2
>
> **Why call today**
> - Active 'Head of GRC & Assurance' role signals a dedicated compliance programme is being built or expanded
> - All four target frameworks (ISO 27001, SOC 2, DORA, NIS2) appear explicitly in security job postings
> - 5 concurrent senior security hires indicate a broad, funded security investment, not isolated headcount
> - French fintech classification makes DORA and NIS2 regulatory obligations, not optional — compliance is mandatory
> - Absence of a trust page despite active compliance framework hiring suggests the programme is mid-build, an ideal entry point for tooling
>
> **Evidence**
> - [ISO 27001: "…the quality of the risk register and the records of risk acceptance. - Manage the ISO 27001 programme and pre"](https://jobs.ashbyhq.com/ledger/1b09c6a3-98ce-4c45-8ae4-7fed697acf06)
> - [SOC 2: "…and the records of risk acceptance. - Manage the ISO 27001 programme and prepare SOC 2 readiness. - Translate"](https://jobs.ashbyhq.com/ledger/1b09c6a3-98ce-4c45-8ae4-7fed697acf06)
> - [DORA: "…SOC 2 readiness. - Translate the legal requirements identified by Legal, including DORA, MiCA and NIS2, into "](https://jobs.ashbyhq.com/ledger/1b09c6a3-98ce-4c45-8ae4-7fed697acf06)
>
> **Next action:** Reach out to the incoming Head of GRC & Assurance with a DORA + ISO 27001 automation pitch, positioning the tool as infrastructure for the compliance programme they are actively standing up.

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

## Evaluation (read the caveats)

`evals/` holds a 40-account gold set, a fixed 25 tuning / 15 held-out split and the full protocol (`evals/report.md`).

| | Before | After |
|---|---|---|
| Rules macro-F1, tuning split (25) | 0.58 | 0.80 |
| Rules macro-F1, held-out split (15) | 0.80 | 0.94 |
| Hot share of all 100 accounts | 30% | 19% |
| `enterprise_language` signals (false-positive fix) | 879 on 79 accounts | 47 on 26 accounts |
| Claude Code vs rules on held-out (macro-F1) | n/a | 0.88 vs 0.94 |
| Claude reasons backed by stored facts (live run) | not measured | 66% (54 of 161 dropped) |

- **Gold labels were written by Claude, not a human** (the intended human reviewer was unavailable). A second, blind Claude
  instance agreed on 39 of 40 (kappa 0.96), but both are the same model family reading the same guidelines.
- **The held-out split is not clean**: the weight search never used it, but I read it repeatedly and wrote some extraction
  rules after seeing those rows. Treat 0.94 as "consistent with the guidelines", not as accuracy on unseen accounts.
- With 15 held-out rows one account moves accuracy by 7 points. A human labelling pass is the next step; `evals/to_review.csv`
  is ready and `python scripts/make_eval_report.py` regenerates everything.
- Every LLM reason must match stored facts (`scoring/factcheck.py`); unsupported reasons are dropped and, if none survive,
  the chain falls back to the rules scorer. The checker verifies *facts* (frameworks, roles, counts, trust-page flags), not
  legal claims such as "this makes DORA mandatory".

## Account briefs with verified citations (`cse brief`)

`cse brief ledger.com [--llm]` writes a one-page brief for a rep: what the public evidence shows, a talk track, and the
inferred buying-committee roles. The point is that nothing in it is unsourced.

1. **Evidence index.** Stored signals, enrichment results and snapshot changes become numbered, citable items (`E1`, `E2`, ...)
   with a URL and a snippet. Emails and phone numbers are redacted at this step.
2. **Writer proposes.** The deterministic writer fills templates; with `--llm`, Claude Code drafts claims with citations and a
   verbatim quote. Model output is untrusted data.
3. **Verifier disposes** (`brief/verifier.py`). A claim is kept only if it cites existing evidence, its quote appears in a cited
   snippet and relates to the claim, every framework it names appears in a cited item, every quoted title is cited, its numbers
   match what they count (framework post counts, open roles, security postings), it makes no trend claim without two snapshots,
   and it contains no email or phone number. Anything else is listed under "Dropped claims" with the reason; if a Claude draft
   keeps fewer than two verified claims the deterministic writer is used instead.
4. **Safe rendering.** Evidence text and model output are escaped; only `http(s)` URLs become links.

Measured on the real 100-account run: the deterministic writer verified 657 of 657 claims; Claude Code drafts verified 20 of 33
(61%) on three accounts. The drops were mostly *true but unverifiable* statements (PCI DSS, SOX, MiCA, NIST are not tracked
frameworks), quotes longer than the stored snippet, and one invented "evidence packs" claim. See
[`reports/sample_brief.md`](reports/sample_brief.md). Also `GET /accounts/{domain}/brief`.

**Limits (honest):** verification checks *anchored facts* (frameworks, titles, counts, flags, quotes) against stored data, not
every word of prose, so a claim can carry a harmless-looking extra clause next to a verified fact; there is no live fetch of the
cited job post (only official ATS APIs and the security/trust pages are permitted sources), so quotes are checked against the
stored snippet only.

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

## Dashboard and human feedback (`/ui`)

`cse serve` also serves a small server-rendered dashboard at <http://127.0.0.1:8000/ui/>: overview (tier counts, hot list with *what changed*), a filterable
account table (HTMX partial swaps), an account page (why this tier, change facts, evidence, the **verified brief with clickable citations**, inferred committee
roles), runs and queue, and a feedback page. No JavaScript of ours, no CDN: HTMX 2.0.4 is vendored (0BSD) and its SHA-256 is pinned by a test.

**Feedback buttons turn reviewer judgement into labels.** On an account page a reviewer answers one question (*should a rep contact this company this week?*) with
Hot / Warm / Cold and an optional company-level note. The verdict is stored with the exact score the reviewer was shown, and the latest verdict per account is its human label:

```powershell
cse feedback summary                 # how many accounts, how often reviewers agree with the shown tier
cse eval --feedback                  # rules / Claude vs HUMAN verdicts (the only real-world accuracy measure here)
cse feedback export --out evalseedback.csv   # gold-compatible CSV (split = feedback) to merge into evals/gold.csv
cse warehouse query feedback_agreement          # false-hot / missed-hot per scorer
```

This closes the loop the evaluation report asked for: the original gold set was written by a model; these labels are human.

The dashboard sits behind the same authentication as the API (next section). Its own defences: a `Host` allow-list against DNS rebinding (`CSE_ALLOWED_HOSTS`), CSRF on every write
(HMAC-signed token in an `HttpOnly; SameSite=Strict` cookie, constant-time compare, same-origin check, all checked *before* any account lookup), a 4 KB streaming body cap, rate limiting, a strict
CSP (`default-src 'none'; script-src 'self'; style-src 'self'`, no inline script or style anywhere), `X-Frame-Options: DENY`, `nosniff`, `no-store`, autoescaped templates and only `http(s)` evidence
links. Notes are one line, 240 characters, redacted for emails, obfuscated emails and phone numbers; **names cannot be detected**, so the UI asks for company-level reasons only.

## Security and authentication

```powershell
cse init-env                                             # .env with random secrets (never printed); refuses to overwrite
docker compose up -d --build                             # compose refuses to start without those secrets
cse apikey create dashboard --scope read --scope feedback    # key shown ONCE, stored only as a SHA-256 digest
cse apikey list; cse apikey revoke 3                     # revocation ends dashboard sessions immediately
curl -H "Authorization: Bearer cse_..." http://127.0.0.1:8000/accounts
```

| Path | Needs |
|---|---|
| `/health`, `/ui/static/*`, `/ui/login` | nothing (health has no data; assets are public) |
| `/webhooks/inbound-lead` | its own HMAC-SHA256 signature (partners hold the webhook secret, not an API key) |
| API, `/docs`, dashboard pages | key with `read` (Bearer or `X-API-Key`; the dashboard uses a signed session cookie, `/ui` only) |
| dashboard verdicts | `feedback` |
| `/metrics` | `metrics` key, or the static token Prometheus reads from `ops/prometheus/metrics.token` |
| `POST /runs` | `admin` (implies every scope) |

Design notes: session cookies and CSRF tokens use **sub-keys derived per purpose** from the configured secret, so someone who holds the webhook secret cannot forge a session; a known default
secret is replaced by a random per-process one rather than trusted; `cse serve` refuses a non-loopback bind with a default secret or with `CSE_AUTH_REQUIRED=false`; the outbound client runs an SSRF
guard on *every* request and *every redirect hop* (http/https only, no loopback/private/link-local/internal or legacy numeric hosts, names that resolve to such addresses refused, resolution
failures fail closed) and re-checks robots.txt on the final host. CI runs `bandit` (medium+ must be zero) and `pip-audit`; Actions are pinned to commit SHAs with least-privilege tokens;
Dependabot, CODEOWNERS, pre-commit (`ruff`, `mypy`, `bandit`, secret/key detection) are configured. Two independent security reviews of the UI and auth layers found 16 issues; all were fixed or
documented in [SECURITY.md](SECURITY.md), including the limits that remain (DNS rebinding between the check and the connection, per-process rate limiters, no TLS in the app).

## Scale test (10x)

`cse bench --database-url postgresql+psycopg://.../cse_bench --accounts 1000` pushes 1,000 synthetic companies through collect, score, sync,
alert, the queue, the warehouse and the API against an in-process fake ATS (real client, adapters, DB and services; no network; the
database name must start with `cse_bench`). Full write-up with the raw reports: [`docs/SCALING.md`](docs/SCALING.md).

| 1,000 accounts | Before | After |
|---|---|---|
| Score (rules) | 4.0 s, 3,929 SQL statements | 1.1 s, 988 |
| Alert report | 1.0 s, 1,032 SQL | 0.15 s, 20 |
| Re-run with nothing changed | 9,829 SQL | 4,895 |
| API connection churn at concurrency 20 | 104 new connections / 600 requests | 0 |

Found by measuring, not guessing: N+1 queries in scoring, sync and the alert report (now bulk-loaded) and an API connection pool smaller than
FastAPI's thread pool (now 20 + 20). Correctness held at scale: injected 2% board failures stayed isolated (`partial` run), a no-change re-run re-scored
0 accounts, and changing 10% of the boards re-scored exactly those. **Timings on this machine vary up to 2x between runs**, so the report quotes deterministic
query counts, an interleaved A/B for the pool change (about +20% throughput) and medians; the write-up also lists what was *not* a bottleneck and what breaks first.

## Analytics warehouse (DuckDB)

Postgres stays the system of record; analysis happens in a separate DuckDB file so heavy questions never touch the operational DB.

```powershell
cse warehouse refresh                       # rebuild warehouse/cse.duckdb (also runs after every successful pipeline job)
cse warehouse queries                       # 14 named questions
cse warehouse query tier_trend              # table | --format json | --format csv
cse warehouse sql "SELECT industry, round(avg(score),1) AS avg FROM v_account_current GROUP BY 1"
cse schedule wh --kind warehouse_refresh --every-minutes 60
```

- **Atomic refresh.** Everything is rebuilt into a private temp file, validated against the *source* row counts, then swapped in with
  `os.replace`: readers never see a half-built file, a failed refresh leaves the old one untouched, and concurrent refreshes cannot
  clobber each other's build. A bulk-insert rewrite took the real 2,363-row refresh from 31.3 s to 0.48 s.
- **No personal data or free text.** Only counts, roles, tiers and timestamps are exported (no signal snippets, lead payloads, reasons or
  next actions); evidence URLs lose their query strings and fragments (ATS links can carry tracking or referral tokens).
- **Views.** `v_account_current`, `v_tier_daily` (latest tier carried forward per day), `v_tier_changes` (flags whether the *same* scorer
  produced both scores, separating real movement from a rules-vs-LLM switch), `v_framework_demand`, `v_pipeline_health`,
  `v_scorer_mix`, `v_lead_funnel`, `v_snapshot_movers`.
- **Guarded ad-hoc SQL.** One `SELECT`/`WITH` only (comments stripped, no DDL/DML/`ATTACH`/`COPY`/file functions), opened read-only with
  `enable_external_access=false`, 1 GB memory, 2 threads and a 15 s cancel timer. The regex is the first line of defence and the engine
  settings are the second; a few harmless statements are over-blocked (anything containing words like `copy` or `load`).

Real run (100 accounts, 494 score rows): the warehouse reproduces the operational tiers (19 hot / 27 warm / 54 cold), and
`scorer_switches` shows where Claude and the rules disagree (for example `enpal.de`: rules 83 hot vs Claude 58 warm).

## Observability (Prometheus + Grafana)

```powershell
docker compose up -d --build        # api, worker, scheduler, postgres, prometheus, grafana
# Prometheus http://127.0.0.1:9090   Grafana http://127.0.0.1:3000 (admin / the GRAFANA_PASSWORD generated by `cse init-env`)
```

| Where | What |
|---|---|
| `GET /metrics` (API) | event metrics + DB-state gauges: accounts by tier, queue depth by status, oldest queued age, DLQ size, last successful run, last-run collect error ratio |
| `cse worker --metrics-port 9102` | event metrics only (jobs, durations, scorer calls, pipeline steps, upstream HTTP); Prometheus finds replicas via DNS (`--scale worker=3`) |
| `ops/prometheus/alerts.yml` | 15 alert rules: no successful run in 26 h, run failed, collect error ratio, stuck queue, dead letters, mostly-unsupported LLM reasons, scorer fallbacks, upstream throttling, API 5xx / p95, webhook signature failures, DB down, scrape targets down |
| `ops/grafana/dashboards/cse.json` | provisioned dashboard: overview, pipeline, upstream, scoring and fact-check, queue, API and webhook, briefs |

Design choices: label values are bounded (route *templates*, tiers, statuses, scorer names; never domains or ids), DB-state gauges are
read at scrape time (10 s cache) so they stay correct whichever process did the work, and a scrape never fails because the DB blinked
(`cse_db_up 0` instead).

Verified in Docker on the real 100-account data: both targets `up`; `cse_accounts{tier}` = 19 / 27 / 54 matching the database; a queued
job produced `cse_jobs_finished_total`, per-step timings and upstream HTTP counters (549 requests, 75 throttled, 0 failures);
`promtool` accepts config and rules; all 15 rules evaluate healthy; all 30 dashboard queries execute; stopping the API made
`ApiTargetDown` go pending and then fire after exactly its 2-minute `for`.

Caveats: `/metrics` needs the metrics token or a `metrics`-scoped key (Prometheus reads the token from `ops/prometheus/metrics.token`); Prometheus and Grafana
bind to loopback in compose. Scorer metrics appear only for the LLM stage:
the deterministic rules pass is not routed through the provider chain.

## Live integrations (verified)

Both integrations were run against real accounts, not only mocked:

- **HubSpot** (service key, CRM v3): a read-only preflight, a 3-company live write, then all 100 companies (100 created, 0 failed). A re-run skips all 100; `--force` on 3 updated them with no duplicates. The four `cse_*` company properties are created on first sync.
- **Slack** (incoming webhook): test message and the hot-accounts report (15 hot) delivered.

```powershell
cse integrations check [--slack-test]    # shows set/not set (never values) + read-only HubSpot probes
cse sync --dry-run                       # what would be pushed
cse sync --limit 3 --yes                 # first live write; a live HubSpot write is refused without --yes
```

URLs are redacted in logs and error messages because a Slack webhook URL is itself a secret. Setup steps (HubSpot service-key scopes, Slack webhook), TLS, backups and
key rotation: [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md). The Slack sink logs delivery failures but does not fail the command, so verify with `--slack-test`.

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
cse init-env                           # random secrets in .env (refuses to overwrite); defaults otherwise: SQLite, local CRM, Markdown report
cse apikey create dashboard            # a key for the API and dashboard (shown once)

cse run --rules-only                   # seed -> collect -> score -> sync -> alert  (~1 min, no API keys)
cse run --llm-top 20                   # additionally score the top 20 with the Claude Code CLI
cse serve                              # http://127.0.0.1:8000/ui/ (sign in with the key) and /docs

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
$sig  = "sha256=" + ((New-Object Security.Cryptography.HMACSHA256 (,[Text.Encoding]::UTF8.GetBytes($env:CSE_WEBHOOK_SECRET))).ComputeHash([Text.Encoding]::UTF8.GetBytes($body)) | ForEach-Object { $_.ToString("x2") }) -join ""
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
- The rules weights were tuned on 25 Claude-labelled accounts (see Evaluation): good for sanity-checking, not a validated model.
- The webhook rate limiter is per-process (fine for one API replica; a shared limiter would need Redis or a DB table).
- Queue workers share Postgres only; there is no separate broker by design (see "Job queue").
- No TLS in the app, per-process rate limiters, and a DNS-rebinding window in the outbound SSRF guard (see [SECURITY.md](SECURITY.md)).
- The Slack sink does not surface delivery failures to the CLI; the session cookie's `Secure` flag depends on the app seeing an https request (verify behind a proxy).
- Gold labels are Claude-authored; a human labelling pass (`evals/to_review.csv`) is the next step.

## Built with Claude Code

Designed and implemented with Claude Code. Claude also acts as one of the runtime scoring providers through the
`claude -p` CLI, so the project works with a Claude Pro login and no API key.
