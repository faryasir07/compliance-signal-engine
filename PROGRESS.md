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
- [ ] B3 eval harness: IN PROGRESS, **BLOCKED on user's blind labels** (`evals/to_review.csv`)
  - done: `evals/README.md` guidelines written BEFORE looking at scores; 40 accounts stratified (14 hot/12 warm/14 cold by
    tier at selection time, spread over country/ATS/industry; seed 20261130, `scripts/build_eval_sample.py`);
    `evals/split.csv` fixed 25 tuning / 15 held-out; `evals/to_review.csv` has no tiers/scores/draft labels.
  - Claude's draft labels (8 hot / 15 warm / 17 cold) are kept OUTSIDE the repo at `d:\GTM-eval-private\draft_labels.csv`
    (sha256 `6a57c870551f56905df57513e83d8d927fa786e13f1bc1bd823dba05f6d97a7f`, written before the user labelled;
    `to_review.csv` sha256 `62a68fea8a6121f8dad04809cfec091dbcfe2cc0e8117170adaeb9b750bd61b2`).
  - next, once user labels arrive: merge -> `evals/gold.csv` (user label = gold); Cohen's kappa + disagreement list (both
    rationales); tune rules ONLY on tuning split; before/after P/R/F1 + tier distribution on held-out in `evals/report.md`;
    20-account Claude re-score vs rules vs gold on held-out; enterprise-language FP fix; LLM reason fact-check (% supported);
    fresh README sample alert; recalibrate to ~10-20% hot (report before/after).
- [ ] B4 research agent | [ ] B5 observability
- [ ] B6 warehouse | [ ] B7 scale test | [ ] B8 dashboard | [ ] B9 hardening | [ ] B10 live integrations | [ ] B11 docs + v1.0.0

## Next step
B3: WAIT for the user's labelled `evals/to_review.csv`, then continue the B3 list above (do not tune before labels exist).

## Known issues / notes for Milestone B
- Fixed during A8: DORA regex matched DevOps 'DORA metrics' (now rejected by context); LLM top-N ranking drifted by mixing scorers (now ranks by rules score; regression test).
- Rules scorer saturates: ~30% of accounts land "hot" (scores 84-100). B3 must tune weights using the gold set.
- Signals are append-only: a signal for a job that was later closed stays in `signals`; snapshots reflect the live board, so use them (not signals) for "what is open now".
- Enrichment follows redirects to other hosts without re-checking robots.txt of the target host (documented trade-off).
- Alert `Run #` is omitted for the standalone `cse alert` command.
