"""`cse` command line: seed | collect | score | sync | alert | run | status | serve."""

from __future__ import annotations

import json
import signal
import threading
from pathlib import Path
from typing import Annotated

import typer
from sqlalchemy import func, select

from cse.config import Settings, get_settings
from cse.db import make_engine, make_session_factory, session_scope, upgrade_schema
from cse.jobs import JobQueue, Worker
from cse.jobs.handlers import build_handlers
from cse.jobs.scheduler import run_scheduler
from cse.logging import configure_logging
from cse.models import Account, Score
from cse.repositories import AccountRepo, RunRepo, SnapshotRepo
from cse.services import alerting
from cse.services.collect import collect
from cse.services.pipeline import Deps, create_run, execute_run
from cse.services.score import score_accounts
from cse.services.seed import load_seed
from cse.services.sync import sync_crm

app = typer.Typer(help="Compliance Signal Engine", no_args_is_help=True, add_completion=False)
SeedOpt = Annotated[Path, typer.Option(help="Seed CSV")]


def _ctx(migrate: bool = True):
    settings = get_settings()
    configure_logging(settings.log_level)
    if migrate:
        upgrade_schema(settings.database_url)
    return settings, make_session_factory(make_engine(settings.database_url))


def _out(data: object) -> None:
    typer.echo(json.dumps(data, indent=2, default=str))


@app.command()
def seed(path: SeedOpt = Path("seeds/companies.csv")) -> None:
    """Load seeds/companies.csv (deduplicated, idempotent)."""
    _, factory = _ctx()
    with session_scope(factory) as s:
        _out(load_seed(s, path))


@app.command("collect")
def collect_cmd(
    limit: Annotated[int | None, typer.Option(help="Only the first N accounts")] = None,
    no_enrich: Annotated[bool, typer.Option(help="Skip security.txt / trust-page checks")] = False,
) -> None:
    """Fetch job boards, extract signals, enrich."""
    settings, factory = _ctx()
    deps = Deps.from_settings(settings, use_llm=False)
    with session_scope(factory) as s:
        counts, errors = collect(
            s,
            deps.client_factory,
            limit=limit,
            enrich=not no_enrich,
            concurrency=settings.collect_concurrency,
            snapshot_min_interval=settings.snapshot_min_interval,
        )
    _out({"counts": counts, "errors": errors[:20]})


@app.command("score")
def score_cmd(
    llm_top: Annotated[int, typer.Option(help="Use the LLM chain for the top N accounts")] = 0,
    force: Annotated[bool, typer.Option(help="Re-score even if inputs are unchanged")] = False,
) -> None:
    """Score accounts (rules for all, LLM chain for the top N)."""
    settings, factory = _ctx()
    deps = Deps.from_settings(settings)
    with session_scope(factory) as s:
        _out(score_accounts(s, deps.chain, llm_top, force))


@app.command("sync")
def sync_cmd(force: bool = False) -> None:
    """Push changed scores to the CRM (HubSpot if HUBSPOT_TOKEN, else local)."""
    settings, factory = _ctx()
    deps = Deps.from_settings(settings, use_llm=False)
    with session_scope(factory) as s:
        _out({"crm": deps.crm.name, **sync_crm(s, deps.crm, force)})


@app.command("alert")
def alert_cmd() -> None:
    """Write the hot-accounts report (and post to Slack if configured)."""
    settings, factory = _ctx()
    deps = Deps.from_settings(settings, use_llm=False)
    with session_scope(factory) as s:
        report = alerting.build_report(s, None)
    _out({"hot": len(report.items), "sinks": alerting.send_report(report, deps.sinks)})


@app.command()
def run(
    limit: Annotated[int | None, typer.Option()] = None,
    llm_top: Annotated[
        int | None, typer.Option(help="LLM-score top N (default CSE_LLM_TOP_N)")
    ] = None,
    rules_only: Annotated[bool, typer.Option(help="Force the deterministic scorer")] = False,
    no_enrich: bool = False,
    seed_first: Annotated[bool, typer.Option("--seed/--no-seed")] = True,
) -> None:
    """Full pipeline: (seed) -> collect -> score -> sync -> alert."""
    settings, factory = _ctx()
    if seed_first and Path("seeds/companies.csv").exists():
        with session_scope(factory) as s:
            load_seed(s, Path("seeds/companies.csv"))
    deps = Deps.from_settings(settings, use_llm=not rules_only)
    run_id = create_run(factory)
    result = execute_run(
        factory,
        deps,
        run_id,
        limit=limit,
        enrich=not no_enrich,
        llm_top_n=0 if rules_only else llm_top,
    )
    _out(result)
    if result["status"] == "failed":
        raise typer.Exit(1)


@app.command()
def enqueue(
    limit: Annotated[int | None, typer.Option()] = None,
    llm_top: Annotated[int | None, typer.Option()] = None,
    rules_only: bool = False,
    no_enrich: bool = False,
) -> None:
    """Queue a pipeline job (deduplicated: one active pipeline job at a time)."""
    _, factory = _ctx()
    payload = {"limit": limit, "llm_top": llm_top, "rules_only": rules_only, "no_enrich": no_enrich}
    with session_scope(factory) as s:
        job, created = JobQueue(s).enqueue(
            "pipeline",
            {k: v for k, v in payload.items() if v not in (None, False)},
            dedupe_key="pipeline",
        )
        _out({"job_id": job.id, "created": created, "status": job.status})


@app.command()
def worker(
    lease: Annotated[float, typer.Option(help="Seconds before a silent job is reclaimed")] = 900,
    poll: Annotated[float, typer.Option(help="Idle poll interval, seconds")] = 2.0,
    max_jobs: Annotated[int | None, typer.Option(help="Exit after N jobs")] = None,
    scheduler: Annotated[bool, typer.Option(help="Also run the scheduler in this process")] = False,
) -> None:
    """Run a queue worker (SIGINT/SIGTERM finish the current job, then exit)."""
    settings, factory = _ctx()
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    if scheduler:
        threading.Thread(target=run_scheduler, args=(factory, stop), daemon=True).start()
    w = Worker(factory, build_handlers(settings, factory), lease_seconds=lease, poll_interval=poll)
    typer.echo(f"worker {w.worker_id} started")
    _out({"jobs_processed": w.run_forever(stop, max_jobs)})


@app.command("scheduler")
def scheduler_cmd(interval: float = 15.0) -> None:
    """Run the scheduler loop (enqueues due schedules)."""
    _, factory = _ctx()
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    run_scheduler(factory, stop, interval)


@app.command("schedule")
def schedule_cmd(
    name: str,
    every_minutes: Annotated[int, typer.Option(min=1)] = 1440,
    rules_only: bool = False,
    llm_top: Annotated[int | None, typer.Option()] = None,
) -> None:
    """Create/update an interval schedule for the pipeline job (default: daily)."""
    _, factory = _ctx()
    payload = {k: v for k, v in {"rules_only": rules_only, "llm_top": llm_top}.items() if v}
    with session_scope(factory) as s:
        sch = JobQueue(s).upsert_schedule(name, "pipeline", every_minutes * 60, payload)
        _out({"name": sch.name, "every_minutes": every_minutes, "next_run_at": sch.next_run_at})


@app.command("queue")
def queue_cmd() -> None:
    """Queue depth, DLQ size and schedules."""
    _, factory = _ctx()
    with session_scope(factory) as s:
        q = JobQueue(s)
        _out(
            {
                **q.stats(),
                "schedules": [
                    {"name": x.name, "every_s": x.interval_seconds, "next": x.next_run_at}
                    for x in q.schedules()
                ],
            }
        )


@app.command("dlq")
def dlq_cmd(
    requeue: Annotated[int | None, typer.Option(help="Re-queue this dead job id")] = None,
) -> None:
    """List dead-lettered jobs, or re-queue one."""
    _, factory = _ctx()
    with session_scope(factory) as s:
        q = JobQueue(s)
        if requeue is not None:
            job = q.requeue_dead(requeue)
            _out({"requeued": job.id if job else None})
            return
        _out(
            [
                {"id": j.id, "kind": j.kind, "attempts": j.attempts, "error": j.last_error}
                for j in q.dead()
            ]
        )


@app.command()
def changes(
    all_: Annotated[
        bool, typer.Option("--all", help="Include accounts with no material change")
    ] = False,
) -> None:
    """Accounts whose public footprint changed between their two latest snapshots."""
    _, factory = _ctx()
    with session_scope(factory) as s:
        snaps = SnapshotRepo(s)
        rows, with_history = [], 0
        for acc in AccountRepo(s).all():
            d = snaps.delta(acc.id)
            if d is None:
                continue
            with_history += 1
            if d.significant or all_:
                rows.append(
                    {
                        "domain": acc.domain,
                        "window_days": round(d.window_days, 2),
                        "facts": d.facts(),
                    }
                )
        _out({"accounts_with_history": with_history, "changed": rows})


@app.command()
def status() -> None:
    """Database and latest-run summary."""
    _, factory = _ctx()
    with session_scope(factory) as s:
        tiers = dict(s.execute(select(Score.tier, func.count()).group_by(Score.tier)).all())
        latest = RunRepo(s).latest()
        _out(
            {
                "accounts": s.scalar(select(func.count(Account.id))),
                "scored_rows": sum(tiers.values()),
                "latest_run": None
                if not latest
                else {"id": latest.id, "status": latest.status, "counts": latest.counts},
            }
        )


@app.command()
def serve(host: str = "127.0.0.1", port: int = 8000, reload: bool = False) -> None:
    """Start the internal API (Swagger UI at /docs)."""
    import uvicorn

    settings: Settings = get_settings()
    configure_logging(settings.log_level)
    upgrade_schema(settings.database_url)
    uvicorn.run("cse.api.factory:app", host=host, port=port, reload=reload)


@app.command("db-upgrade")
def db_upgrade() -> None:
    """Apply Alembic migrations."""
    upgrade_schema(get_settings().database_url)
    typer.echo("schema at head")
