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
  - STALE until B3: README sample alert + `reports/sample_alert.md` still contain the old "velocity" wording (pre-B2 run).
- [ ] B3 eval harness | [ ] B4 research agent | [ ] B5 observability
- [ ] B6 warehouse | [ ] B7 scale test | [ ] B8 dashboard | [ ] B9 hardening | [ ] B10 live integrations | [ ] B11 docs + v1.0.0

## Next step
B3: eval harness (gold set, recalibrate to 10-20% hot, enterprise-language FP fix, LLM reason fact-check, fresh sample alert).

## Known issues / notes for Milestone B
- Fixed during A8: DORA regex matched DevOps 'DORA metrics' (now rejected by context); LLM top-N ranking drifted by mixing scorers (now ranks by rules score; regression test).
- Rules scorer saturates: ~30% of accounts land "hot" (scores 84-100). B3 must tune weights using the gold set.
- Signals are append-only: a signal for a job that was later closed stays in `signals`; snapshots reflect the live board, so use them (not signals) for "what is open now".
- Enrichment follows redirects to other hosts without re-checking robots.txt of the target host (documented trade-off).
- Alert `Run #` is omitted for the standalone `cse alert` command.
