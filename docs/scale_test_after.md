# Scale test

1,000 synthetic accounts on postgresql; fake ATS latency 20 ms per request, 2% boards failing, 5% throttled once (429), collect concurrency 8. No network: the real client, adapters, extraction, DB, scoring, CRM, alerts, queue, warehouse and API run against an in-process fake.

## Pipeline stages

| Stage | Seconds | Items/s | SQL statements | Notes |
|---|---|---|---|---|
| seed | 1.455 | 687.3 | 2,000 |  |
| collect (first) | 23.461 | 42.6 | 7,758 | collected=982, failed=18, new_signals=8934, snapshots=982, http_throttled_429=39, errors=18 |
| score (rules, all) | 1.143 | 874.9 | 988 | scored=982, skipped_unchanged=0 |
| sync (LocalCRM) | 1.264 | 791.1 | 1,967 | failed=0, synced=982, skipped_unchanged=0 |
| alert report | 0.151 | 6622.5 | 20 | hot_items=15 |
| full run, nothing changed | 13.515 | 74.0 | 4,895 | status=partial |
| full run, 10% boards changed | 19.665 | 50.9 | 5,231 | status=partial, rescored=98 |
| warehouse refresh | 2.041 | 8357.2 | 16 | rows=17057, duckdb_seconds=1.987 |

## Queue

3,000 jobs, 4 workers: enqueue 284.6/s, drain 98.4/s (30.5 s). Succeeded 3,000; processed more than once: 0.

## API under load

800 requests per run at concurrency 20: median 127.6 req/s over 3 runs ([116.1, 127.6, 129.2]), errors none.

| Endpoint | n | p50 ms | p95 ms | p99 ms |
|---|---|---|---|---|
| `/health` | 50 | 96.0 | 150.4 | 180.5 |
| `/accounts?limit=50` | 200 | 154.1 | 222.1 | 248.9 |
| `/accounts?tier=hot&limit=50` | 100 | 147.8 | 215.5 | 232.6 |
| `/accounts/{d}` | 200 | 143.3 | 212.6 | 224.4 |
| `/accounts/{d}/changes` | 100 | 138.9 | 201.0 | 266.4 |
| `/accounts/{d}/brief` | 50 | 166.3 | 231.9 | 265.7 |
| `/queue` | 50 | 136.2 | 190.1 | 238.5 |
| `/metrics` | 50 | 39.7 | 88.2 | 164.5 |

## Database

| Table | MB | Rows |
|---|---|---|
| signals | 4.85 | 9,060 |
| jobs | 0.94 | 3,000 |
| contacts | 0.93 | 4,933 |
| accounts | 0.91 | 1,000 |
| scores | 0.56 | 1,080 |
| crm_sync | 0.24 | 982 |
| account_snapshots | 0.21 | 982 |
| runs | 0.05 | 2 |

| Hot query | Execution ms | Plan root |
|---|---|---|
| latest_scores | 3.24 | Seq Scan |
| accounts_page | 7.25 | Limit |
| signals_for_account | 0.18 | Sort |
| snapshots_latest_two | 0.1 | Limit |
| claim_next_job | 0.12 | Limit |

Peak process memory: 176.2 MB. Environment: Python 3.12.5, 16 CPUs, Windows-11-10.0.26300-SP0; Postgres 16 in Docker on the same machine.
