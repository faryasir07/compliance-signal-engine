# Scale test: 10x (1,000 accounts)

Question: does the system still behave when the account list is 10x larger (100 -> 1,000), and where is the first bottleneck?

```powershell
cse bench --database-url "postgresql+psycopg://cse:cse@localhost:5432/cse_bench" --accounts 1000 --out docs\scale_test_after.md --json docs\scale_test_after.json
```

The command refuses to run against a Postgres database whose name does not start with `cse_bench`, drops and recreates it, and never touches your data.
Raw reports: [`scale_test_baseline.md`](scale_test_baseline.md) (before any change) and [`scale_test_after.md`](scale_test_after.md) (JSON next to each).

## What is real and what is simulated

| Real (the code under test) | Simulated |
|---|---|
| PoliteClient (retries, Retry-After, robots.txt), the four ATS adapters, extraction, enrichment | the network: an in-process ASGI fake of Greenhouse/Lever/Ashby/Personio plus trust pages (`cse.bench.fake_ats`), 20 ms per request |
| Postgres 16, Alembic schema, SQLAlchemy, all services, the queue and workers, the warehouse, the FastAPI app and middleware | fault injection: 2% of boards return HTTP 500, 5% return HTTP 429 once |
| 1,000 deterministic companies with the real ATS mix (47/44/5/4%), job counts from a long-tailed distribution, framework and security-role rates modelled on the real run | LLM scoring is excluded (rules only): its cost is per call, not per account |

Everything ran on one Windows machine (16 CPUs) with Postgres in Docker on the same host. Per-host pacing is off in the bench (`min_interval=0`) so the numbers measure *our* code; see "Projection" for what polite pacing adds.

## Results

| Stage (1,000 accounts) | Before | After | Change |
|---|---|---|---|
| Score (rules, all accounts) | 4.0 s, 3,929 SQL statements | **1.1 s, 988** | 3.5x faster, 75% fewer queries |
| CRM sync (LocalCRM) | 3.0 s, 2,948 | **1.3 s, 1,967** | 2.4x faster |
| Alert report | 1.0 s, 1,032 | **0.15 s, 20** | 6.6x faster, 98% fewer queries |
| Full re-run, nothing changed | 18.9 s, 9,829 | **13.5 s, 4,895** | 50% fewer queries |
| Collect (first run) | 24.2 s, 7,758 | 23.5 s, 7,758 | unchanged (bounded by simulated latency) |
| Warehouse refresh (17,057 rows) | 1.6 s | 1.6-2.0 s | unchanged |

Correctness at scale held: 982 of 1,000 accounts collected (the 18 failures are the injected 2%, isolated per account, run status `partial`);
a re-run with nothing changed re-scored **0** accounts; after changing 10% of the boards exactly **98** were re-scored.
Queue: 3,000 jobs across 4 workers, every job processed exactly once (about 100-145 jobs/s depending on the moment; pipeline jobs run once a day, so this is far from a limit).
Peak process memory for the whole benchmark: 176 MB.

## Bottlenecks found

1. **N+1 queries in scoring, sync and the alert report (fixed).** Each did 1-4 queries per account. Signals, snapshot deltas, latest scores and CRM rows are now loaded in bulk
   (`SignalRepo.for_accounts`, `SnapshotRepo.deltas` via one window query, `CrmSyncRepo.for_target`). Same results, verified by the full test suite.
2. **API connection pool (fixed).** SQLAlchemy's default pool (5 + 10 overflow) is smaller than FastAPI's thread pool, so under 20 concurrent requests the API opened and discarded
   database connections constantly: **104 new connections per 600 requests before, 0 after**. In an interleaved A/B on the same machine this was worth about **+20% throughput and -17% median latency**
   (142 vs 118 req/s; 131 vs 158 ms). `make_engine` now sizes the pool at 20 + 20.
3. **Lease scan on every job (fixed, minor).** Workers scanned for expired leases before every job; now at most every 30 s.

## Measurement noise (read this before quoting numbers)

This machine's throughput swings by up to **2x between runs** (the same API load measured 115-237 req/s on different minutes with identical code). The query counts above are deterministic;
the timings are not. That is why the pool change is reported from an *interleaved* A/B, why the API stage is the median of three runs after a warm-up, and why the headline for the API is
"about 130-240 req/s at concurrency 20 on one process", not a single figure.

## Not bottlenecks (measured)

- **Database.** 17k rows, tables under 5 MB, hot queries 0.1-7 ms (`EXPLAIN ANALYZE`, in the raw report). At roughly 100x this size the `latest score per account` pattern
  (`max(id) ... group by account_id`) would want a denormalised `latest_score_id` on `accounts`; not needed now.
- **Queue.** About 100-145 jobs/s with 4 workers; half of each job is Postgres round trips (commits, pre-ping). A single `UPDATE ... RETURNING` claim would cut that, but the system needs about one job a day.
- **Warehouse.** 1.6-2 s for 17k rows after the bulk-insert rewrite in B6.

## Headroom and what would break first

- **One API process saturates around 130-240 req/s** (Python CPU, not the DB). Scale with more replicas behind a load balancer (`docker compose up --scale api=N`); do **not** use uvicorn `--workers`,
  because `/metrics` would then report one arbitrary worker (prometheus_client needs multiprocess mode for that).
- **`collect` does about 8 SQL statements per account** (signal re-sync, snapshot, contacts, account update). It is the largest remaining query count (7.8k per run) and the next thing to batch if the fleet grows 10x again.
- **Upstream pacing is the real limit, not our code.** All Greenhouse boards share one host, and the client spaces requests to a host by 0.1 s: about 47 s for 470 boards, in parallel with the other ATS hosts. The real 100-account run
  absorbed 75 HTTP 429s and took about a minute, so **1,000 real accounts is a projection of roughly 5-10 minutes per collection** (not measured; depends on the ATS rate limits that day).
- **LLM scoring is per call, not per account**: about 16 s per Claude Code call, so top-20 is roughly 5 minutes regardless of fleet size; top-100 would be about 27 minutes (use the Anthropic API scorer with concurrency for that).

## Limits of this test

In-process fake network (no TLS, DNS or real rate limits), one machine, 1,000 accounts (not 100,000), synthetic text (real postings are longer and messier, so extraction CPU per account is probably higher), and the API load generator shares the machine with the server and Postgres.
