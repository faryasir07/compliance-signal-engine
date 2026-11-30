# Scale test

1,000 synthetic accounts on postgresql; fake ATS latency 20 ms per request, 2% boards failing, 5% throttled once (429), collect concurrency 8. No network: the real client, adapters, extraction, DB, scoring, CRM, alerts, queue, warehouse and API run against an in-process fake.

## Pipeline stages

| Stage | Seconds | Items/s | SQL statements | Notes |
|---|---|---|---|---|
| seed | 1.479 | 676.1 | 2,000 |  |
| collect (first) | 24.175 | 41.4 | 7,758 | collected=982, failed=18, new_signals=8934, snapshots=982, http_throttled_429=39, errors=18 |
| score (rules, all) | 4.008 | 249.5 | 3,929 | scored=982, skipped_unchanged=0 |
| sync (LocalCRM) | 2.994 | 334.0 | 2,948 | failed=0, synced=982, skipped_unchanged=0 |
| alert report | 1.002 | 998.0 | 1,032 | hot_items=15 |
| full run, nothing changed | 18.939 | 52.8 | 9,829 | status=partial |
| full run, 10% boards changed | 19.861 | 50.3 | 10,263 | status=partial, rescored=98 |
| warehouse refresh | 1.58 | 10795.6 | 16 | rows=17057, duckdb_seconds=1.55 |

## Queue

3,000 jobs, 4 workers: enqueue 478.4/s, drain 134.1/s (22.37 s). Succeeded 3,000; processed more than once: 0.

## API under load

800 requests, concurrency 20: 115.2 req/s, errors none.

| Endpoint | n | p50 ms | p95 ms | p99 ms |
|---|---|---|---|---|
| `/health` | 50 | 101.2 | 174.1 | 211.9 |
| `/accounts?limit=50` | 200 | 167.1 | 235.8 | 264.7 |
| `/accounts?tier=hot&limit=50` | 100 | 165.2 | 242.8 | 267.2 |
| `/accounts/{d}` | 200 | 158.7 | 239.4 | 279.2 |
| `/accounts/{d}/changes` | 100 | 165.5 | 234.7 | 269.3 |
| `/accounts/{d}/brief` | 50 | 182.2 | 281.7 | 324.8 |
| `/queue` | 50 | 166.1 | 228.4 | 245.1 |
| `/metrics` | 50 | 48.8 | 90.0 | 96.1 |

## Database

| Table | MB | Rows |
|---|---|---|
| signals | 4.85 | 9,060 |
| jobs | 0.94 | 3,000 |
| contacts | 0.93 | 4,933 |
| accounts | 0.81 | 1,000 |
| scores | 0.55 | 1,080 |
| crm_sync | 0.23 | 982 |
| account_snapshots | 0.21 | 982 |
| runs | 0.05 | 2 |

| Hot query | Execution ms | Plan root |
|---|---|---|
| latest_scores | 2.51 | Seq Scan |
| accounts_page | 5.08 | Limit |
| signals_for_account | 0.1 | Sort |
| snapshots_latest_two | 0.11 | Limit |
| claim_next_job | 0.12 | Limit |

Peak process memory: 0.0 MB.
