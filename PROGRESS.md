# PROGRESS

## Milestone A: core system
- [x] A1 Foundation + data model (Alembic, 7 tables, constraints/indexes)
- [x] A2 Seed discovery: 100 verified boards in `seeds/companies.csv` (47 Greenhouse, 44 Ashby, 5 Personio, 4 Lever)
- [x] A3 Ingestion (adapters, PoliteClient, extraction, enrichment, dedup, role committee)
- [x] A4 Scoring chain (AnthropicAPI -> ClaudeCode -> Rules), input_hash skip
- [x] A5 CRM (LocalCRM, HubSpotCRM) + alerts (Markdown, Slack, failure alert)
- [x] A6 API + HMAC inbound-lead webhook + rate limiter
- [x] A7 CLI, Dockerfile, compose, CI (ci.yml, daily.yml)
- [x] A8 Tests, real run, README v1
- [x] Milestone A report delivered; user said "continue" with adjustments (below)

## Milestone B
Adjustments from user: B2 real run-over-run deltas (no "velocity" claim without two snapshots); B3 recalibrate rules to
~10-20% hot, cut enterprise-language false positives (exclude procurement job families), LLM reason fact-check (% supported),
fresh README sample alert; B9 re-check robots.txt on final host after redirects; B10 ASK user for HUBSPOT_TOKEN and
SLACK_WEBHOOK_URL when reached; keep `.vscode/` ignored. Repo stays PRIVATE until the user makes it public at the end.

- [x] B0 Private repo https://github.com/faryasir07/compliance-signal-engine
  - ci.yml green on first push: https://github.com/faryasir07/compliance-signal-engine/actions/runs/46265802313
  - daily.yml via workflow_dispatch, success: https://github.com/faryasir07/compliance-signal-engine/actions/runs/46265883603
  - note: Actions emit a Node 20 deprecation warning (checkout@v4, setup-python@v5, upload-artifact@v4); harmless, revisit in B9
- [x] B1 job queue: `jobs`/`schedules` tables (migration 0002), SKIP LOCKED claim, retries+backoff, DLQ, lease reaping,
  scheduler, `cse enqueue|worker|scheduler|schedule|queue|dlq`, `/queue` endpoints, compose worker+scheduler.
  97 tests, 97% cov. Real proof on Postgres 16: 4 processes x 200 jobs, each ran once (50/50/50/50).
  Also fixed: structlog bound to a closed stderr after CliRunner (now resolves sys.stderr lazily).
- [x] B2 change detection: `account_snapshots` (migration 0003), `changes.py` deltas, `hiring_velocity` -> `hiring_volume`,
  `ScoringInput.change` (replaces `velocity`), trend guard (no velocity/momentum/surge claims without 2 snapshots; chain falls
  back), rules "why now" points, alerts "What changed" + movers section, `cse changes`, `GET /accounts/{d}/changes`,
  daily.yml caches cse.db so history accumulates. 123 tests, 97% cov. Real Postgres: 2 collects -> 100 snapshots each,
  0 material changes minutes apart (expected); real alert has 0 trend words.
  - (sample alert refreshed in B3)
- [x] B3 eval harness (details + caveats in `evals/report.md`):
  - gold set `evals/gold.csv` (40 accounts, 25 tuning / 15 held-out). **Labels are Claude's draft, no human review** (user was
    unavailable). Draft hash recorded before tuning: sha256 `6a57c870...a7f` (file kept outside repo at `d:\GTM-eval-private`).
    Independent blind 2nd labeler (subagent): 39/40 agree, kappa 0.96 (`evals/inter_rater.json`, `labels_rater2.csv`).
  - rules tuned on tuning split only (`scripts/tune_rules.py`, run 3x: 2 reruns fixed bugs in the tuner itself): tuning macro-F1
    0.58 -> 0.80; held-out 0.80 -> 0.94 (n=15, NOT clean: extraction rules were written after reading those rows); hot share 30% -> 19%.
  - new features/rules: `frameworks_in_security_roles`, `grc_roles`, large-org cap (>=300 roles cannot be hot), `hot_gate` knob,
    rules scores versioned by weights hash (64-char digest; retuning never shadows a valid LLM score), LLM top-N ranked on live rules.
  - `enterprise_language` false positives: 879 signals/79 accounts -> 47/26. Stale signals now pruned on collect (empty-board guard).
  - reason fact-check (`scoring/factcheck.py`): live Claude run 107/161 reasons supported (66%), 54 dropped; hot alert 58/58 pass
    (`scripts/check_alert.py`); trend guard widened. Claude vs rules vs gold on held-out: 0.88 vs 0.94 macro-F1.
  - fresh README sample alert + `reports/sample_alert.md`; `cse eval`, `cse score --llm-gold-split`.
  - supervisor pattern: `.claude/agents/repo-supervisor.md`; subagents used: blind labeler, read-only code reviewer (8 findings: 7 fixed, 1 documented).
  - OPEN: human label pass over `evals/to_review.csv` (replace `gold_label`, re-run `scripts/make_eval_report.py`); raw LLM output not stored so
    fact-check rates across checker versions are not comparable.
- [x] B4 `cse brief` + citation verifier (`brief/`, `services/brief.py`, `privacy.py`): evidence index E1.., deterministic + Claude writers,
  verifier (cites exist, quote in snippet and related, frameworks/titles cited, numbers bound to what they count, no trend w/o history, no PII),
  safe Markdown render, `GET /accounts/{d}/brief`. Real data: deterministic 657/657 claims verified over 100 accounts; Claude drafts 20/33 (61%).
  Review subagent found 7 issues (6 fixed, 1 documented: free-text claims can carry unverified extra clauses). `reports/sample_brief.md`.
- [x] B5 observability: `metrics.py` (event metrics + scrape-time DB gauges), API `/metrics`, `cse worker --metrics-port`, instrumented
  API/pipeline/scorer chain/fact-check/worker/briefs/webhook; `ops/` prometheus.yml + 15 alert rules + Grafana dashboard (rules and
  dashboard drafted by a subagent, validated by me). Compose gets prometheus + grafana (loopback only). Verified in Docker on real data:
  targets up, gauges match the DB, promtool OK, 15/15 rules healthy, 30/30 dashboard queries OK, `ApiTargetDown` fired after its 2m `for`.
  Caveats: rules-only scoring bypasses the provider chain, so scorer metrics cover the LLM stage only.
- [x] B6 DuckDB warehouse (`warehouse/`, `cse warehouse refresh|queries|query|sql`, scheduled `warehouse_refresh` job, auto-queued after each pipeline job):
  atomic private-temp swap validated vs source counts, no PII/free text, 8 views, 14 named queries, guarded read-only SQL (timeout/memory limits).
  Real data: 2,363 rows, refresh 0.48 s after bulk-insert rewrite (was 31 s); tiers match Postgres. Review subagent: 7 findings, 6 fixed, 1 documented (guard over-blocks some harmless words).
  daily.yml refreshes + summarises the warehouse. 278 tests, 98% cov.
- [x] B7 10x scale test (`cse.bench`, `cse bench`, `docs/SCALING.md`, raw reports in docs/): 1,000 synthetic accounts through every stage on Postgres 16 with an in-process fake ATS
  (2% failing, 5% throttled boards). Fixed N+1s (score 4.0->1.1 s, 3,929->988 SQL; alert 1.0->0.15 s, 1,032->20 SQL; full re-run SQL 9,829->4,895), API pool 5+10 -> 20+20
  (104 -> 0 connections opened per 600 requests; ~+20% throughput in an interleaved A/B), lease scan throttled. Correctness at scale: 0 re-scores when nothing changed, exactly the changed 10% re-scored.
  Timings noisy (up to 2x between runs on this machine): docs quote query counts + medians. Queue ~100-145 jobs/s, not a bottleneck. 291 tests.
- [x] B8 Jinja2 + HTMX dashboard (`web/`, `/ui`): overview, accounts (HTMX partials), account detail with verified brief + citations, runs/queue, feedback page; `feedback` table (migration 0004),
  verdicts stored against the shown score; `cse feedback summary|export`, `cse eval --feedback`, warehouse `fact_feedback` + `v_feedback_agreement`. Vendored htmx 2.0.4 (sha256 pinned), strict CSP, signed CSRF,
  Host allow-list, streaming body cap, rate limit. Review subagent: 8 findings, 7 fixed (DNS rebinding, signed tokens, body cap, NUL bytes, score binding, history restore, guard order) + 1 mitigated (names in notes).
  Verified: real-data crawl (60 pages, 0 errors, 0 inline scripts), wheel contents, Docker image. 319 tests. (authentication added in B9; compose binds 127.0.0.1)
- [x] B9 hardening: (1) robots.txt re-checked on the FINAL host after every redirect hop, plus an SSRF guard on every request and hop (single choke point `PoliteClient.request`; legacy numeric IP forms blocked, DNS failures fail closed);
  (2) API-key auth for API + dashboard + /metrics (hashed keys, scopes, signed sessions with derived sub-keys, `cse apikey`, `cse init-env`, secure-default refusals);
  (3) bandit (0 medium+), pip-audit (clean), defusedxml for the Personio feed, pre-commit, CODEOWNERS, SECURITY.md, Dependabot, CI security job, Actions pinned to SHAs + least-privilege tokens.
  Review subagent found 8 more issues (7 fixed, 1 documented: DNS-rebinding window). Found and fixed a vacuous test of my own (redirect-following hid a failed auth). Verified: real-network enrichment unchanged
  (12 accounts), Docker stack with auth (401/403/303 matrix, login flow, Prometheus bearer scrape, hostile Host 400).
- [x] B10 live integrations: HubSpot (service key) preflight green, 3-company live write then all 100 synced (100 created, 0 failed, re-run = 100 skipped, `--force` on 3 = updated not duplicated); Slack webhook live (test + hot-accounts alert, 15 hot) after rotating a webhook exposed in a screenshot. Secrets redacted from URLs/logs; `cse integrations check`; `cse sync --dry-run/--limit/--yes` guard; `docs/DEPLOYMENT.md`. Found: Slack sink reports success even when delivery is unverified (documented).

## Next step
B10: live HubSpot + Slack and a deployment guide. STOP AND ASK THE USER for HUBSPOT_TOKEN and SLACK_WEBHOOK_URL before anything live (keep them in `.env` only, never in files that are committed).

## Known issues / notes for Milestone B
- Fixed during A8: DORA regex matched DevOps 'DORA metrics' (now rejected by context); LLM top-N ranking drifted by mixing scorers (now ranks by rules score; regression test).
- Signals are append-only: a signal for a job that was later closed stays in `signals`; snapshots reflect the live board, so use them (not signals) for "what is open now".
- Enrichment follows redirects to other hosts without re-checking robots.txt of the target host (documented trade-off).
- Alert `Run #` is omitted for the standalone `cse alert` command.
