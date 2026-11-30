"""Scale-test runner: seed -> collect -> score -> sync -> alert -> re-runs -> queue -> warehouse -> API.

Every stage reports wall time and the number of SQL statements it issued (a cheap way to spot N+1
access patterns). Network is replaced by an in-process fake ATS; everything else is the real code.
"""

from __future__ import annotations

import asyncio
import os
import platform
import statistics
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import Engine, event, text
from sqlalchemy.engine import make_url

from cse.api.app import create_app
from cse.bench.fake_ats import FakeAts
from cse.bench.fleet import make_fleet
from cse.config import Settings
from cse.db import make_engine, make_session_factory, session_scope, upgrade_schema
from cse.http import PoliteClient
from cse.jobs import JobQueue, Worker
from cse.repositories import AccountRepo
from cse.services import alerting
from cse.services.collect import collect
from cse.services.pipeline import Deps, create_run, execute_run
from cse.services.score import score_accounts
from cse.services.sync import sync_crm
from cse.warehouse import refresh_warehouse


async def _no_sleep(_: float) -> None:
    return None


def peak_rss_mb() -> float | None:
    """Peak resident memory of this process (Windows via psapi, Unix via resource)."""
    try:
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes

            class Counters(ctypes.Structure):
                _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
                    (n, ctypes.c_size_t)
                    for n in (
                        "PeakWorkingSetSize",
                        "WorkingSetSize",
                        "QuotaPeakPagedPoolUsage",
                        "QuotaPagedPoolUsage",
                        "QuotaPeakNonPagedPoolUsage",
                        "QuotaNonPagedPoolUsage",
                        "PagefileUsage",
                        "PeakPagefileUsage",
                    )
                ]

            c = Counters()
            c.cb = ctypes.sizeof(c)
            kernel32, psapi = ctypes.windll.kernel32, ctypes.windll.psapi
            kernel32.GetCurrentProcess.restype = wintypes.HANDLE
            psapi.GetProcessMemoryInfo.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(Counters),
                wintypes.DWORD,
            ]
            psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
            if not psapi.GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(c), c.cb):
                return None
            return round(c.PeakWorkingSetSize / 1e6, 1)
        import resource

        return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)
    except Exception:
        return None


@dataclass
class Stage:
    name: str
    seconds: float
    queries: int
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def per_second(self) -> float | None:
        n = self.extra.get("items")
        return round(n / self.seconds, 1) if n and self.seconds else None


class QueryCounter:
    def __init__(self, engine: Engine) -> None:
        self.count = 0
        self._lock = threading.Lock()
        event.listen(engine, "before_cursor_execute", self._on)

    def _on(self, *_: object) -> None:
        with self._lock:
            self.count += 1


@contextmanager
def stage(
    name: str, counter: QueryCounter, out: list[Stage], **extra: Any
) -> Iterator[dict[str, Any]]:
    q0, t0 = counter.count, time.perf_counter()
    info: dict[str, Any] = dict(extra)
    yield info
    out.append(Stage(name, round(time.perf_counter() - t0, 3), counter.count - q0, info))


def fresh_database(url: str) -> str:
    """Create an empty benchmark database. For Postgres the name must start with `cse_bench`."""
    u = make_url(url)
    if u.get_backend_name() == "sqlite":
        return url
    if not (u.database or "").startswith("cse_bench"):
        raise ValueError("refusing to drop a database whose name does not start with 'cse_bench'")
    admin = make_engine(u.set(database="postgres").render_as_string(hide_password=False))
    with admin.connect().execution_options(isolation_level="AUTOCOMMIT") as c:
        c.execute(text(f'DROP DATABASE IF EXISTS "{u.database}" WITH (FORCE)'))
        c.execute(text(f'CREATE DATABASE "{u.database}"'))
    admin.dispose()
    return url


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    return s[min(len(s) - 1, int(round(p / 100 * (len(s) - 1))))]


def _client_factory(fake: FakeAts, settings: Settings) -> Callable[[], PoliteClient]:
    def make() -> PoliteClient:
        http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=fake.app),
            headers={"User-Agent": settings.user_agent},
            follow_redirects=True,
            timeout=20,
        )
        return PoliteClient(
            settings.user_agent, min_interval=0, sleep=_no_sleep, max_retries=2, client=http
        )

    return make


async def _api_load(
    app: Any, domains: list[str], requests: int, concurrency: int
) -> dict[str, Any]:
    paths = [
        ("/health", 1),
        ("/accounts?limit=50", 4),
        ("/accounts?tier=hot&limit=50", 2),
        ("/accounts/{d}", 4),
        ("/accounts/{d}/changes", 2),
        ("/accounts/{d}/brief", 1),
        ("/queue", 1),
        ("/metrics", 1),
    ]
    plan = [p for p, w in paths for _ in range(w)]
    sem = asyncio.Semaphore(concurrency)
    lat: dict[str, list[float]] = {p: [] for p, _ in paths}
    errors: dict[str, int] = {}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://bench"
    ) as c:

        async def one(i: int) -> None:
            tmpl = plan[i % len(plan)]
            path = tmpl.replace("{d}", domains[(i * 7919) % len(domains)])
            async with sem:
                t0 = time.perf_counter()
                try:
                    r = await c.get(path)
                    ok = r.status_code == 200
                except Exception:
                    ok = False
                lat[tmpl].append((time.perf_counter() - t0) * 1000)
                if not ok:
                    errors[tmpl] = errors.get(tmpl, 0) + 1

        t0 = time.perf_counter()
        await asyncio.gather(*(one(i) for i in range(requests)))
        wall = time.perf_counter() - t0
    return {
        "requests": requests,
        "concurrency": concurrency,
        "wall_s": round(wall, 2),
        "rps": round(requests / wall, 1),
        "errors": errors,
        "endpoints": {
            p: {
                "n": len(v),
                "p50_ms": round(percentile(v, 50), 1),
                "p95_ms": round(percentile(v, 95), 1),
                "p99_ms": round(percentile(v, 99), 1),
            }
            for p, v in lat.items()
            if v
        },
    }


def _drain_queue(factory: Any, jobs: int, workers: int) -> dict[str, Any]:
    with session_scope(factory) as s:
        q = JobQueue(s)
        t0 = time.perf_counter()
        for i in range(jobs):
            q.enqueue("noop", {"i": i})
        enq = time.perf_counter() - t0
    stop = threading.Event()
    ws = [
        Worker(factory, {"noop": lambda p: {}}, worker_id=f"bench{i}", poll_interval=0.01)
        for i in range(workers)
    ]
    t0 = time.perf_counter()
    threads = [threading.Thread(target=w.run_forever, args=(stop,)) for w in ws]
    for t in threads:
        t.start()
    while True:
        with session_scope(factory) as s:
            st = JobQueue(s).stats()
        if st["queued"] == 0 and st["running"] == 0:
            break
        time.sleep(0.05)
    drain = time.perf_counter() - t0
    stop.set()
    for t in threads:
        t.join(timeout=10)
    with session_scope(factory) as s:
        st = JobQueue(s).stats()
        reruns = s.execute(text("SELECT count(*) FROM jobs WHERE attempts <> 1")).scalar() or 0
    return {
        "jobs": jobs,
        "workers": workers,
        "enqueue_per_s": round(jobs / enq, 1),
        "drain_per_s": round(jobs / drain, 1),
        "drain_s": round(drain, 2),
        "succeeded": st["succeeded"],
        "processed_more_than_once": reruns,
    }


def _db_profile(engine: Engine) -> dict[str, Any]:
    """Postgres only: table sizes and EXPLAIN ANALYZE timing of the hottest queries."""
    if engine.dialect.name != "postgresql":
        return {}
    out: dict[str, Any] = {"tables": {}, "queries": {}}
    queries = {
        "latest_scores": (
            "SELECT s.* FROM scores s WHERE s.id = (SELECT max(id) FROM scores WHERE account_id = s.account_id)"
        ),
        "accounts_page": (
            "SELECT a.id FROM accounts a LEFT JOIN scores s ON s.id = (SELECT max(id) FROM scores "
            "WHERE account_id = a.id) ORDER BY s.score DESC NULLS LAST LIMIT 50"
        ),
        "signals_for_account": "SELECT * FROM signals WHERE account_id = 500 ORDER BY detected_at DESC",
        "snapshots_latest_two": (
            "SELECT * FROM account_snapshots WHERE account_id = 500 ORDER BY taken_at DESC, id DESC LIMIT 2"
        ),
        "claim_next_job": (
            "SELECT * FROM jobs WHERE status = 'queued' AND run_after <= now() ORDER BY run_after, id "
            "LIMIT 1 FOR UPDATE SKIP LOCKED"
        ),
    }
    with engine.connect() as c:
        for t, size, rows in c.execute(
            text(
                "SELECT t.relname, pg_total_relation_size(c.oid), t.n_live_tup FROM pg_class c "
                "JOIN pg_stat_user_tables t ON t.relid = c.oid ORDER BY 2 DESC"
            )
        ):
            out["tables"][t] = {"mb": round(size / 1e6, 2), "rows": rows}
        for name, sql in queries.items():
            plan = c.execute(text(f"EXPLAIN (ANALYZE, FORMAT JSON) {sql}")).scalar()
            top = (plan or [{}])[0]
            out["queries"][name] = {
                "exec_ms": round(top["Execution Time"], 2),
                "node": top["Plan"]["Node Type"],
            }
        c.rollback()
    return out


def run_scale_test(
    url: str,
    accounts: int = 1000,
    *,
    latency_ms: float = 20.0,
    concurrency: int = 8,
    error_rate: float = 0.02,
    throttle_rate: float = 0.05,
    changed_fraction: float = 0.10,
    queue_jobs: int = 3000,
    queue_workers: int = 4,
    api_requests: int = 800,
    api_concurrency: int = 20,
    seed: int = 7,
) -> dict[str, Any]:
    fresh_database(url)
    upgrade_schema(url)
    engine = make_engine(url)
    counter = QueryCounter(engine)
    factory = make_session_factory(engine)
    tmp = Path(tempfile.mkdtemp(prefix="cse_bench_"))
    settings = Settings(
        database_url=url,
        reports_dir=str(tmp / "reports"),
        anthropic_api_key="",
        hubspot_token="",  # nosec B106
        slack_webhook_url="",  # nosec B106 - empty placeholder, not a password
        allowed_hosts="*",
        auth_required=False,  # the benchmark measures the app, not the key lookup  # the in-process ASGI client uses an arbitrary Host
        webhook_rate_limit=10**6,
    )
    fake = FakeAts(
        seed=seed, latency_ms=latency_ms, error_rate=error_rate, throttle_rate=throttle_rate
    )
    deps = Deps.from_settings(settings, use_llm=False)
    deps.client_factory = _client_factory(fake, settings)
    stages: list[Stage] = []
    fleet = make_fleet(accounts, seed)

    with stage("seed", counter, stages, items=accounts) as _, session_scope(factory) as s:
        repo = AccountRepo(s)
        for c in fleet:
            repo.upsert_company(c)
    with (
        stage("collect (first)", counter, stages, items=accounts) as info,
        session_scope(factory) as s,
    ):
        counts, errors = collect(s, deps.client_factory, concurrency=settings.collect_concurrency)
        info.update(counts=counts, errors=len(errors))
    with (
        stage("score (rules, all)", counter, stages, items=accounts) as info,
        session_scope(factory) as s,
    ):
        info["counts"] = score_accounts(s)
    with (
        stage("sync (LocalCRM)", counter, stages, items=accounts) as info,
        session_scope(factory) as s,
    ):
        info["counts"] = sync_crm(s, deps.crm)
    with (
        stage("alert report", counter, stages, items=accounts) as info,
        session_scope(factory) as s,
    ):
        info["hot_items"] = len(alerting.build_report(s, None).items)

    with stage("full run, nothing changed", counter, stages, items=accounts) as info:
        info["status"] = execute_run(factory, deps, create_run(factory))["status"]
    changed = [c.board_token for c in fleet[: int(accounts * changed_fraction)] if c.board_token]
    fake.bump(changed)
    with stage("full run, 10% boards changed", counter, stages, items=accounts) as info:
        res = execute_run(factory, deps, create_run(factory))
        info.update(status=res["status"], rescored=res["counts"].get("score_scored"))

    wh_path = tmp / "wh.duckdb"
    with stage("warehouse refresh", counter, stages) as info, session_scope(factory) as s:
        out = refresh_warehouse(s, wh_path)
        info.update(
            rows=sum(out["rows"].values()),
            duckdb_seconds=out["seconds"],
            items=sum(out["rows"].values()),
        )

    queue = _drain_queue(factory, queue_jobs, queue_workers)
    with session_scope(factory) as s:
        domains = [a.domain for a in AccountRepo(s).all()]
    app = create_app(settings, factory)
    asyncio.run(_api_load(app, domains, 100, api_concurrency))  # warm-up: connection pool, caches
    runs = sorted(
        (asyncio.run(_api_load(app, domains, api_requests, api_concurrency)) for _ in range(3)),
        key=lambda r: r["rps"],
    )
    api = {**runs[1], "runs_rps": [r["rps"] for r in runs]}  # median of 3 runs
    return {
        "accounts": accounts,
        "settings": {
            "latency_ms": latency_ms,
            "collect_concurrency": settings.collect_concurrency,
            "error_rate": error_rate,
            "throttle_rate": throttle_rate,
            "changed_fraction": changed_fraction,
            "database": make_url(url).get_backend_name(),
        },
        "stages": [
            {
                "name": x.name,
                "seconds": x.seconds,
                "queries": x.queries,
                "per_s": x.per_second,
                **x.extra,
            }
            for x in stages
        ],
        "fake_ats_hits": dict(fake.hits),
        "queue": queue,
        "api": api,
        "db": _db_profile(engine),
        "peak_rss_mb": peak_rss_mb(),
        "environment": {
            "python": platform.python_version(),
            "os": platform.platform(),
            "cpus": os.cpu_count(),
            "pool": [engine.pool.size(), engine.pool._max_overflow]  # type: ignore[attr-defined]
            if hasattr(engine.pool, "size")
            else None,
        },
        "median_stage_s": statistics.median(x.seconds for x in stages),
    }
