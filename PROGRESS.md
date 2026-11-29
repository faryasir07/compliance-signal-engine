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
- [ ] **WAITING for user to say "continue" (Milestone A report delivered)**

## Milestone B (not started)
B1 job queue | B2 change detection | B3 eval harness | B4 research agent | B5 observability |
B6 warehouse | B7 scale test | B8 dashboard | B9 hardening | B10 live integrations | B11 docs + v1.0.0

## Next step
Wait for "continue", then B1.

## Known issues / notes for Milestone B
- Fixed during A8: DORA regex matched DevOps 'DORA metrics' (now rejected by context); LLM top-N ranking drifted by mixing scorers (now ranks by rules score; regression test).
- Rules scorer saturates: ~30% of accounts land "hot" (scores 84-100). B3 must tune weights using the gold set.
- `hiring_velocity` is a bucketed open-role count; real "velocity" needs run-over-run snapshots (B2).
- Enrichment follows redirects to other hosts without re-checking robots.txt of the target host (documented trade-off).
- Alert `Run #` is omitted for the standalone `cse alert` command.
