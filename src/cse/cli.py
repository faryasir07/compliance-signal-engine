"""`cse` command line: seed | collect | score | sync | alert | run | status | serve."""

from __future__ import annotations

import csv
import json
import os
import re
import secrets
import signal
import threading
from pathlib import Path
from typing import Annotated

import typer
from prometheus_client import start_http_server
from sqlalchemy import func, select

from cse import metrics as metrics_mod
from cse.auth import ApiKeyRepo, insecure_defaults
from cse.brief.writers import ClaudeBriefWriter
from cse.config import Settings, get_settings
from cse.db import make_engine, make_session_factory, session_scope, upgrade_schema
from cse.evals import evaluate_scorer, feedback_rows, gold_inputs, load_gold
from cse.jobs import JobQueue, Worker
from cse.jobs.handlers import build_handlers
from cse.jobs.scheduler import run_scheduler
from cse.logging import configure_logging
from cse.models import Account, Score
from cse.repositories import AccountRepo, FeedbackRepo, RunRepo, SnapshotRepo
from cse.scoring import RulesScorer
from cse.scoring.llm import ClaudeCodeScorer
from cse.services import alerting
from cse.services.brief import AccountNotFound, generate_brief
from cse.services.collect import collect
from cse.services.pipeline import Deps, create_run, execute_run
from cse.services.score import score_accounts
from cse.services.seed import load_seed
from cse.services.sync import sync_crm
from cse.warehouse import NAMED, UnsafeSql, refresh_warehouse, run_named, run_select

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
    llm_gold_split: Annotated[
        str | None, typer.Option(help="Also LLM-score gold accounts: tuning | held_out | all")
    ] = None,
    gold: Annotated[Path, typer.Option(help="Gold CSV")] = Path("evals/gold.csv"),
) -> None:
    """Score accounts (rules for all, LLM chain for the top N)."""
    settings, factory = _ctx()
    deps = Deps.from_settings(settings)
    extra: frozenset[str] = frozenset()
    if llm_gold_split:
        if llm_gold_split not in ("tuning", "held_out", "all"):
            raise typer.BadParameter("use tuning, held_out or all", param_hint="--llm-gold-split")
        extra = frozenset(
            r.domain
            for r in load_gold(gold)
            if llm_gold_split == "all" or r.split == llm_gold_split
        )
    with session_scope(factory) as s:
        _out(score_accounts(s, deps.chain, llm_top, force, extra))


@app.command("sync")
def sync_cmd(
    force: bool = False,
    limit: Annotated[
        int | None, typer.Option(help="Push at most N accounts (first live run: 3)")
    ] = None,
    dry_run: Annotated[
        bool, typer.Option(help="Count what would be pushed; write nothing")
    ] = False,
    yes: Annotated[bool, typer.Option(help="Confirm a LIVE write to HubSpot")] = False,
) -> None:
    """Push changed scores to the CRM (HubSpot if HUBSPOT_TOKEN, else local)."""
    settings, factory = _ctx()
    deps = Deps.from_settings(settings, use_llm=False)
    if deps.crm.name == "hubspot" and not (dry_run or yes):
        typer.echo(
            "Live HubSpot write: re-run with --dry-run to preview, or --yes to confirm.", err=True
        )
        raise typer.Exit(2)
    with session_scope(factory) as s:
        _out({"crm": deps.crm.name, **sync_crm(s, deps.crm, force, limit, dry_run)})


integrations_app = typer.Typer(
    help="Check live HubSpot / Slack configuration", no_args_is_help=True
)


@integrations_app.command("check")
def integrations_check(
    slack_test: Annotated[bool, typer.Option(help="Send one test message to Slack")] = False,
) -> None:
    """Preflight: shows whether tokens are set (never their values) and runs read-only probes."""
    import asyncio

    from cse.alerts.sinks import SlackWebhook
    from cse.crm.hubspot import HubSpotCRM

    settings = get_settings()
    configure_logging(settings.log_level)
    report: dict[str, object] = {
        "hubspot_token": "set" if settings.hubspot_token else "not set",
        "slack_webhook": "set" if settings.slack_webhook_url else "not set",
    }
    if settings.hubspot_token:
        report["hubspot"] = asyncio.run(
            HubSpotCRM(settings.hubspot_token, settings.user_agent).check()
        )
    if settings.slack_webhook_url and slack_test:
        hook = SlackWebhook(settings.slack_webhook_url, settings.user_agent)
        asyncio.run(hook.send_failure("cse integrations check", "Test message, safe to ignore."))
        report["slack_test"] = "sent (check the channel)"
    elif settings.slack_webhook_url:
        report["slack_test"] = "skipped (use --slack-test)"
    _out(report)


app.add_typer(integrations_app, name="integrations")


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


@app.command("brief")
def brief_cmd(
    domain: str,
    llm: Annotated[
        bool, typer.Option(help="Let Claude Code draft the claims (verified either way)")
    ] = False,
    out: Annotated[Path, typer.Option(help="Output directory")] = Path("briefs"),
    show: Annotated[bool, typer.Option("--show", help="Print the Markdown")] = False,
) -> None:
    """Write a one-page account brief in which every claim carries a verified citation."""
    domain = domain.strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9.\-]*", domain):  # becomes a filename: no separators
        raise typer.BadParameter("not a plausible domain name", param_hint="DOMAIN")
    settings, factory = _ctx()
    writer = None
    if llm:
        cc = ClaudeCodeScorer(settings.claude_cli, settings.claude_timeout)
        if not cc.available():
            raise typer.BadParameter("claude CLI not found; omit --llm", param_hint="--llm")
        writer = ClaudeBriefWriter(cc)
    try:
        with session_scope(factory) as s:
            vb, md = generate_brief(s, domain, writer)
    except AccountNotFound:
        typer.echo(f"unknown account: {domain}", err=True)
        raise typer.Exit(2) from None
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"{vb.brief.domain}.md"
    path.write_text(md, encoding="utf-8", newline="\n")
    if show:
        typer.echo(md)
    _out(
        {
            "path": str(path),
            "writer": vb.brief.writer,
            "claims_verified": vb.verified,
            "claims_total": vb.total,
            "dropped": [{"text": v.claim.text, "problems": v.problems} for v in vb.dropped],
            "notes": vb.notes,
        }
    )


@app.command("eval")
def eval_cmd(
    gold: Annotated[Path, typer.Option(help="Gold CSV")] = Path("evals/gold.csv"),
    split: Annotated[str | None, typer.Option(help="tuning | held_out (default: both)")] = None,
    scorer: Annotated[str, typer.Option(help="rules | claude_code | anthropic_api")] = "rules",
    feedback: Annotated[
        bool, typer.Option("--feedback", help="Use human dashboard verdicts instead of gold.csv")
    ] = False,
) -> None:
    """Compare a scorer's tiers with the gold labels (precision/recall/F1, kappa, confusion)."""
    _, factory = _ctx()
    with session_scope(factory) as s:
        rows = feedback_rows(s) if feedback else load_gold(gold)
        if not rows:
            typer.echo("no feedback yet: open /ui and give some verdicts", err=True)
            raise typer.Exit(2)
        inputs = gold_inputs(s, rows)
        if scorer == "rules":
            rs = RulesScorer()
            tiers: dict[str, str] = {d: rs.score(i).tier for d, i in inputs.items()}
        else:
            stored = AccountRepo(s).latest_scores(scorer)
            by_domain = {
                a.domain: stored[a.id].tier for a in AccountRepo(s).all() if a.id in stored
            }
            tiers = {d: by_domain[d] for d in inputs if d in by_domain}
            inputs = {d: i for d, i in inputs.items() if d in tiers}
    splits = [None] if feedback else ([split] if split else ["tuning", "held_out", None])
    _out(
        {
            (sp or "all"): evaluate_scorer(rows, inputs, lambda i: tiers[i.domain], sp)
            for sp in splits
        }
    )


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
    metrics_port: Annotated[
        int, typer.Option(help="Serve Prometheus /metrics on this port (0 = off)")
    ] = 0,
) -> None:
    """Run a queue worker (SIGINT/SIGTERM finish the current job, then exit)."""
    settings, factory = _ctx()
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    if metrics_port:
        start_http_server(metrics_port, registry=metrics_mod.REGISTRY)
        typer.echo(f"metrics on :{metrics_port}/metrics")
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
    kind: Annotated[str, typer.Option(help="pipeline | warehouse_refresh")] = "pipeline",
) -> None:
    """Create/update an interval schedule (default: the pipeline job, daily)."""
    if kind not in ("pipeline", "warehouse_refresh"):
        raise typer.BadParameter("use pipeline or warehouse_refresh", param_hint="--kind")
    _, factory = _ctx()
    opts = {"rules_only": rules_only, "llm_top": llm_top} if kind == "pipeline" else {}
    payload = {k: v for k, v in opts.items() if v}
    with session_scope(factory) as s:
        sch = JobQueue(s).upsert_schedule(name, kind, every_minutes * 60, payload)
        _out({"name": sch.name, "every_minutes": every_minutes, "next_run_at": sch.next_run_at})


warehouse_app = typer.Typer(help="DuckDB analytics warehouse", no_args_is_help=True)
app.add_typer(warehouse_app, name="warehouse")


def _table(cols: list[str], rows: list[tuple[object, ...]]) -> str:
    cells = [[("" if v is None else str(v)) for v in r] for r in rows]
    widths = [max([len(c)] + [len(r[i]) for r in cells]) for i, c in enumerate(cols)]
    line = lambda vals: "  ".join(v.ljust(w) for v, w in zip(vals, widths, strict=True))  # noqa: E731
    return "\n".join([line(cols), line(["-" * w for w in widths]), *[line(r) for r in cells]])


@warehouse_app.command("refresh")
def warehouse_refresh(path: Annotated[str | None, typer.Option(help="DuckDB file")] = None) -> None:
    """Rebuild the warehouse from the operational database (atomic swap)."""
    settings, factory = _ctx()
    with session_scope(factory) as s:
        _out(refresh_warehouse(s, path or settings.warehouse_path))


@warehouse_app.command("queries")
def warehouse_queries() -> None:
    """List the named analytics queries."""
    for name, (desc, _) in sorted(NAMED.items()):
        typer.echo(f"{name:20} {desc}")


@warehouse_app.command("query")
def warehouse_query(
    name: str,
    limit: Annotated[int, typer.Option(min=1, max=5000)] = 50,
    fmt: Annotated[str, typer.Option("--format", help="table | json | csv")] = "table",
    path: Annotated[str | None, typer.Option(help="DuckDB file")] = None,
) -> None:
    """Run a named analytics query."""
    settings = get_settings()
    try:
        cols, rows = run_named(path or settings.warehouse_path, name, limit)
    except (KeyError, FileNotFoundError) as e:
        typer.echo(str(e.args[0]), err=True)
        raise typer.Exit(2) from None
    _emit(cols, rows, fmt)


@warehouse_app.command("sql")
def warehouse_sql(
    query: str,
    limit: Annotated[int, typer.Option(min=1, max=5000)] = 100,
    fmt: Annotated[str, typer.Option("--format", help="table | json | csv")] = "table",
    path: Annotated[str | None, typer.Option(help="DuckDB file")] = None,
) -> None:
    """Run ad-hoc read-only SQL (a single SELECT/WITH; the file is opened read-only)."""
    settings = get_settings()
    try:
        cols, rows = run_select(path or settings.warehouse_path, query, limit)
    except (UnsafeSql, FileNotFoundError) as e:
        typer.echo(f"rejected: {e}", err=True)
        raise typer.Exit(2) from None
    except Exception as e:  # DuckDB parser/binder errors
        typer.echo(f"query failed: {e}", err=True)
        raise typer.Exit(1) from None
    _emit(cols, rows, fmt)


def _emit(cols: list[str], rows: list[tuple[object, ...]], fmt: str) -> None:
    if fmt == "json":
        _out([dict(zip(cols, r, strict=True)) for r in rows])
    elif fmt == "csv":
        import csv as _csv
        import io

        buf = io.StringIO()
        w = _csv.writer(buf)
        w.writerow(cols)
        w.writerows(rows)
        typer.echo(buf.getvalue().rstrip("\n"))
    else:
        typer.echo(_table(cols, rows))


apikey_app = typer.Typer(help="API keys for the API, dashboard and metrics", no_args_is_help=True)
app.add_typer(apikey_app, name="apikey")


@apikey_app.command("create")
def apikey_create(
    name: Annotated[str, typer.Argument(help="Label such as dashboard-review (not a person)")],
    scope: Annotated[
        list[str] | None,
        typer.Option("--scope", help="read, feedback, metrics, admin (repeatable)"),
    ] = None,
    days: Annotated[int, typer.Option(min=0, help="Lifetime in days (0 = never expires)")] = 90,
) -> None:
    """Create a key. It is printed ONCE and stored only as a SHA-256 digest."""
    _, factory = _ctx()
    try:
        with session_scope(factory) as s:
            key, row = ApiKeyRepo(s).create(name, scope or ["read", "feedback"], days or None)
            info = {
                "id": row.id,
                "name": row.name,
                "scopes": row.scopes,
                "expires_at": row.expires_at,
            }
    except ValueError as e:
        raise typer.BadParameter(str(e)) from e
    typer.echo(f"API key (shown once, store it now):\n{key}\n", err=False)
    _out(info)


@apikey_app.command("list")
def apikey_list() -> None:
    """Keys with status and last use (never the key itself)."""
    _, factory = _ctx()
    with session_scope(factory) as s:
        rows = []
        for k in ApiKeyRepo(s).list():
            state = "revoked" if k.revoked_at else ("active" if ApiKeyRepo.usable(k) else "expired")
            rows.append(
                {
                    "id": k.id,
                    "name": k.name,
                    "prefix": k.prefix + "...",
                    "scopes": k.scopes,
                    "status": state,
                    "expires_at": k.expires_at,
                    "last_used_at": k.last_used_at,
                }
            )
        _out(rows)


@apikey_app.command("revoke")
def apikey_revoke(key_id: int) -> None:
    """Revoke a key; dashboard sessions started with it end immediately."""
    _, factory = _ctx()
    with session_scope(factory) as s:
        ok = ApiKeyRepo(s).revoke(key_id)
    _out({"revoked": ok})
    if not ok:
        raise typer.Exit(1)


def _write_private(path: Path, text: str, mode: int) -> None:
    """Write `text` to a file that is created with `mode` (a no-op on Windows)."""
    path.unlink(missing_ok=True)  # an existing file would keep its old, possibly wider, mode
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
        f.write(text)


@app.command("init-env")
def init_env(
    path: Annotated[Path, typer.Option(help="File to write")] = Path(".env"),
    example: Annotated[Path, typer.Option(help="Template")] = Path(".env.example"),
    token_file: Annotated[Path, typer.Option(help="Prometheus bearer token file")] = Path(
        "ops/prometheus/metrics.token"
    ),
    force: Annotated[bool, typer.Option(help="Overwrite an existing file")] = False,
) -> None:
    """Write .env with freshly generated secrets (webhook, Grafana, metrics token). Idempotent-safe:
    refuses to overwrite unless --force. Secret values are never printed."""
    if path.exists() and not force:
        typer.echo(
            f"{path} already exists; use --force to regenerate (this rotates every secret)",
            err=True,
        )
        raise typer.Exit(1)
    secrets_ = {
        "CSE_WEBHOOK_SECRET": secrets.token_hex(32),
        "GRAFANA_PASSWORD": secrets.token_urlsafe(18),
        "CSE_METRICS_TOKEN": secrets.token_urlsafe(32),
    }
    lines = example.read_text(encoding="utf-8").splitlines() if example.exists() else []
    seen: set[str] = set()
    out_lines = []
    for line in lines:
        key = line.split("=", 1)[0].strip()
        if key in secrets_ and not line.lstrip().startswith("#"):
            out_lines.append(f"{key}={secrets_[key]}")
            seen.add(key)
        else:
            out_lines.append(line)
    out_lines += [f"{k}={v}" for k, v in secrets_.items() if k not in seen]
    # created with the final permissions from the first byte (no readable window); `.env` is owner
    # only. The metrics token must be readable by the Prometheus container (user `nobody`), so it is
    # 0644: it only unlocks aggregate /metrics, and the host directory is the real boundary.
    _write_private(path, "\n".join(out_lines) + "\n", 0o600)
    token_file.parent.mkdir(parents=True, exist_ok=True)
    _write_private(token_file, secrets_["CSE_METRICS_TOKEN"], 0o644)
    _out(
        {
            "wrote": [str(path), str(token_file)],
            "next": "cse apikey create dashboard --scope read --scope feedback",
        }
    )


feedback_app = typer.Typer(help="Human verdicts from the dashboard", no_args_is_help=True)
app.add_typer(feedback_app, name="feedback")


@feedback_app.command("summary")
def feedback_summary() -> None:
    """How many accounts have a human verdict and how often it agrees with the shown tier."""
    _, factory = _ctx()
    with session_scope(factory) as s:
        _out(FeedbackRepo(s).summary())


@feedback_app.command("export")
def feedback_export(
    out: Annotated[Path, typer.Option(help="CSV (gold.csv columns plus context)")] = Path(
        "evals/feedback.csv"
    ),
) -> None:
    """Write the latest verdict per account as a gold-compatible CSV (notes are redacted)."""
    _, factory = _ctx()
    with session_scope(factory) as s:
        by_id = {a.id: a.domain for a in AccountRepo(s).all()}
        latest = sorted(FeedbackRepo(s).latest_by_account().values(), key=lambda f: f.id)
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(
                [
                    "domain",
                    "split",
                    "gold_label",
                    "label_source",
                    "rationale",
                    "tier_at_time",
                    "scorer",
                    "created_at",
                ]
            )
            for fb in latest:
                w.writerow(
                    [
                        by_id[fb.account_id],
                        "feedback",
                        fb.label,
                        "human-feedback",
                        fb.note,
                        fb.tier_at_time or "",
                        fb.scorer or "",
                        fb.created_at.isoformat(),
                    ]
                )
        _out({"path": str(out), "rows": len(latest)})


@app.command("bench")
def bench_cmd(
    database_url: Annotated[
        str, typer.Option(help="Dedicated bench DB (Postgres name must start with cse_bench)")
    ],
    accounts: Annotated[int, typer.Option(min=10, max=20000)] = 1000,
    latency_ms: Annotated[float, typer.Option(help="Simulated per-request ATS latency")] = 20.0,
    out: Annotated[Path | None, typer.Option(help="Write the Markdown report here")] = None,
    json_out: Annotated[Path | None, typer.Option("--json", help="Write the raw JSON here")] = None,
) -> None:
    """Synthetic scale test against an in-process fake ATS (no network, never touches your data)."""
    from cse.bench import render, run_scale_test

    configure_logging("WARNING")
    report = run_scale_test(database_url, accounts, latency_ms=latency_ms)
    md = render(report)
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(md, encoding="utf-8", newline="\n")
    if json_out:
        json_out.write_text(
            json.dumps(report, indent=1, default=str), encoding="utf-8", newline="\n"
        )
    typer.echo(md)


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
def serve(
    host: str = "127.0.0.1",
    port: int = 8000,
    reload: bool = False,
    trust_proxy: Annotated[
        str,
        typer.Option(
            help="Comma-separated IPs of reverse proxies whose X-Forwarded-For is trusted "
            "(so rate limits see real client addresses). Default: 127.0.0.1 only."
        ),
    ] = "127.0.0.1",
) -> None:
    """Start the internal API (Swagger UI at /docs; requires an API key unless auth is off)."""
    import uvicorn

    settings: Settings = get_settings()
    configure_logging(settings.log_level)
    problems = insecure_defaults(settings, host)
    if problems:
        for p in problems:
            typer.echo(f"refusing to serve on {host}: {p}", err=True)
        raise typer.Exit(1)
    upgrade_schema(settings.database_url)
    if settings.auth_required:
        factory = make_session_factory(make_engine(settings.database_url))
        with session_scope(factory) as s:
            if not ApiKeyRepo(s).list():
                typer.echo(
                    "no API keys yet: create one with `cse apikey create dashboard`", err=True
                )
    else:
        typer.echo("WARNING: authentication is disabled (CSE_AUTH_REQUIRED=false)", err=True)
    uvicorn.run(
        "cse.api.factory:app",
        host=host,
        port=port,
        reload=reload,
        proxy_headers=True,
        forwarded_allow_ips=trust_proxy,
    )


@app.command("db-upgrade")
def db_upgrade() -> None:
    """Apply Alembic migrations."""
    upgrade_schema(get_settings().database_url)
    typer.echo("schema at head")
