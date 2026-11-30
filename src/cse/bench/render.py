"""Render a scale-test report dict as Markdown."""

from __future__ import annotations

from typing import Any


def render(report: dict[str, Any], title: str = "Scale test") -> str:
    s = report["settings"]
    out = [
        f"# {title}",
        "",
        f"{report['accounts']:,} synthetic accounts on {s['database']}; fake ATS latency {s['latency_ms']:g} ms per request, "
        f"{s['error_rate']:.0%} boards failing, {s['throttle_rate']:.0%} throttled once (429), collect concurrency "
        f"{s['collect_concurrency']}. No network: the real client, adapters, extraction, DB, scoring, CRM, alerts, queue, "
        "warehouse and API run against an in-process fake.",
        "",
        "## Pipeline stages",
        "",
        "| Stage | Seconds | Items/s | SQL statements | Notes |",
        "|---|---|---|---|---|",
    ]
    for st in report["stages"]:
        notes = []
        if "counts" in st and isinstance(st["counts"], dict):
            c = st["counts"]
            for k in (
                "collected",
                "failed",
                "new_signals",
                "snapshots",
                "scored",
                "synced",
                "skipped_unchanged",
                "http_throttled_429",
            ):
                if k in c:
                    notes.append(f"{k}={c[k]}")
        for k in ("status", "rescored", "hot_items", "rows", "duckdb_seconds", "errors"):
            if k in st:
                notes.append(f"{k}={st[k]}")
        out.append(
            f"| {st['name']} | {st['seconds']} | {st['per_s'] if st['per_s'] is not None else ''} | {st['queries']:,} | {', '.join(notes)} |"
        )
    q = report["queue"]
    out += [
        "",
        "## Queue",
        "",
        f"{q['jobs']:,} jobs, {q['workers']} workers: enqueue {q['enqueue_per_s']}/s, drain {q['drain_per_s']}/s "
        f"({q['drain_s']} s). Succeeded {q['succeeded']:,}; processed more than once: {q['processed_more_than_once']}.",
        "",
        "## API under load",
        "",
        f"{report['api']['requests']} requests per run at concurrency {report['api']['concurrency']}: "
        f"median {report['api']['rps']} req/s over 3 runs ({report['api'].get('runs_rps')}), "
        f"errors {report['api']['errors'] or 'none'}.",
        "",
        "| Endpoint | n | p50 ms | p95 ms | p99 ms |",
        "|---|---|---|---|---|",
    ]
    for p, v in report["api"]["endpoints"].items():
        out.append(f"| `{p}` | {v['n']} | {v['p50_ms']} | {v['p95_ms']} | {v['p99_ms']} |")
    db = report.get("db") or {}
    if db:
        out += ["", "## Database", "", "| Table | MB | Rows |", "|---|---|---|"]
        out += [f"| {t} | {v['mb']} | {v['rows']:,} |" for t, v in list(db["tables"].items())[:8]]
        out += ["", "| Hot query | Execution ms | Plan root |", "|---|---|---|"]
        out += [f"| {n} | {v['exec_ms']} | {v['node']} |" for n, v in db["queries"].items()]
    env = report.get("environment") or {}
    out += [
        "",
        f"Peak process memory: {report.get('peak_rss_mb')} MB. Environment: Python {env.get('python')}, "
        f"{env.get('cpus')} CPUs, {env.get('os')}; Postgres 16 in Docker on the same machine.",
        "",
    ]
    return "\n".join(out)
