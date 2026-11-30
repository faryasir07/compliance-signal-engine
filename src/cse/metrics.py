"""Prometheus metrics. One registry, bounded label values only (no domains, ids or free text).

Event counters/histograms are incremented where the work happens (API middleware, pipeline, scorer
chain, worker, brief service). State gauges (queue depth, tiers, last successful run) are computed
from the database at scrape time by `DbStateCollector`, so any process that serves `/metrics`
reports the same truth no matter which process did the work.
"""

from __future__ import annotations

import time
from collections.abc import Iterable

from prometheus_client import (
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)
from prometheus_client.core import GaugeMetricFamily, Metric
from prometheus_client.registry import Collector
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from cse import __version__

REGISTRY = CollectorRegistry(auto_describe=True)
CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

BUILD_INFO = Gauge("cse_build_info", "Build information", ["version"], registry=REGISTRY)
BUILD_INFO.labels(__version__).set(1)

# --- API ----------------------------------------------------------------------------------------
HTTP_REQUESTS = Counter(
    "cse_http_requests_total",
    "API requests by route template, method and status class",
    ["method", "route", "status"],
    registry=REGISTRY,
)
HTTP_DURATION = Histogram(
    "cse_http_request_duration_seconds",
    "API request latency",
    ["route"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5),
    registry=REGISTRY,
)
WEBHOOK_LEADS = Counter(
    "cse_webhook_leads_total", "Inbound leads accepted, by tier", ["tier"], registry=REGISTRY
)
WEBHOOK_REJECTED = Counter(
    "cse_webhook_rejected_total",
    "Inbound webhook calls rejected",
    ["reason"],  # invalid_signature | rate_limited | invalid_payload
    registry=REGISTRY,
)

# --- pipeline -----------------------------------------------------------------------------------
RUNS = Counter("cse_runs_total", "Pipeline runs by final status", ["status"], registry=REGISTRY)
RUN_DURATION = Histogram(
    "cse_run_duration_seconds",
    "Pipeline run wall time",
    buckets=(10, 30, 60, 120, 300, 600, 1200, 3600),
    registry=REGISTRY,
)
STEP_DURATION = Histogram(
    "cse_step_duration_seconds",
    "Pipeline step wall time",
    ["step"],  # collect | score | sync | alert
    buckets=(0.1, 0.5, 1, 5, 15, 60, 180, 600),
    registry=REGISTRY,
)
COLLECT_ACCOUNTS = Counter(
    "cse_collect_accounts_total", "Accounts collected", ["result"], registry=REGISTRY
)
SIGNALS = Counter(
    "cse_signals_total", "Signal changes during collection", ["change"], registry=REGISTRY
)  # change: added | removed_stale
SNAPSHOTS = Counter("cse_snapshots_total", "Account snapshots stored", registry=REGISTRY)
UPSTREAM_HTTP = Counter(
    "cse_upstream_http_total",
    "Outbound HTTP to public sources",
    ["kind"],  # request | retry | throttled_429 | failure
    registry=REGISTRY,
)
CRM_SYNC = Counter("cse_crm_sync_total", "CRM sync outcomes", ["result"], registry=REGISTRY)
ALERTS_SENT = Counter("cse_alerts_total", "Alert dispatches", ["kind"], registry=REGISTRY)

# --- scoring ------------------------------------------------------------------------------------
SCORER_CALLS = Counter(
    "cse_scorer_calls_total",
    "Scorer attempts by provider and outcome",
    ["scorer", "outcome"],  # ok | error | guard_rejected | no_supported_reason
    registry=REGISTRY,
)
SCORER_DURATION = Histogram(
    "cse_scorer_duration_seconds",
    "Scorer latency",
    ["scorer"],
    buckets=(0.001, 0.01, 0.1, 1, 5, 15, 30, 60, 120),
    registry=REGISTRY,
)
LLM_REASONS = Counter(
    "cse_llm_reasons_total",
    "LLM-written reasons by fact-check result",
    ["result"],  # supported | unsupported
    registry=REGISTRY,
)

# --- queue / worker -----------------------------------------------------------------------------
JOBS_FINISHED = Counter(
    "cse_jobs_finished_total",
    "Jobs processed by this worker",
    ["kind", "status"],  # succeeded | retry | dead | lost_lease
    registry=REGISTRY,
)
JOB_DURATION = Histogram(
    "cse_job_duration_seconds",
    "Job handler wall time",
    ["kind"],
    buckets=(0.1, 1, 5, 30, 60, 180, 600, 1800),
    registry=REGISTRY,
)

FEEDBACK = Counter(
    "cse_feedback_total",
    "Reviewer verdicts recorded in the dashboard",
    ["label"],
    registry=REGISTRY,
)

AUTH = Counter(
    "cse_auth_total",
    "Authentication outcomes",
    ["result"],  # ok | missing | invalid | revoked | expired | forbidden | login_ok | login_failed
    registry=REGISTRY,
)

# --- briefs -------------------------------------------------------------------------------------
BRIEF_CLAIMS = Counter(
    "cse_brief_claims_total",
    "Brief claims by writer and verification result",
    ["writer", "result"],  # verified | dropped
    registry=REGISTRY,
)


class DbStateCollector(Collector):
    """Gauges read from the database at scrape time (cached briefly to keep scrapes cheap)."""

    def __init__(self, factory: sessionmaker[Session], ttl: float = 10.0) -> None:
        self.factory = factory
        self.ttl = ttl
        self._cache: tuple[float, list[Metric]] = (0.0, [])

    def collect(self) -> Iterable[Metric]:
        now = time.monotonic()
        if now - self._cache[0] < self.ttl and self._cache[1]:
            yield from self._cache[1]
            return
        try:
            metrics = self._read()
        except Exception:  # a scrape must never fail because the DB blinked
            up = GaugeMetricFamily("cse_db_up", "1 if the metrics DB query succeeded")
            up.add_metric([], 0)
            yield up
            return
        self._cache = (now, metrics)
        yield from metrics

    def _read(self) -> list[Metric]:
        from datetime import UTC, datetime

        from cse.models import Account, Job, Run
        from cse.repositories import AccountRepo

        out: list[Metric] = []
        up = GaugeMetricFamily("cse_db_up", "1 if the metrics DB query succeeded")
        up.add_metric([], 1)
        out.append(up)
        with self.factory() as s:
            accounts = GaugeMetricFamily("cse_accounts", "Accounts by latest tier", labels=["tier"])
            tiers = {"hot": 0, "warm": 0, "cold": 0}
            for sc in AccountRepo(s).latest_scores().values():
                tiers[sc.tier] = tiers.get(sc.tier, 0) + 1
            for tier, n in tiers.items():
                accounts.add_metric([tier], n)
            out.append(accounts)
            total = GaugeMetricFamily("cse_accounts_total", "Accounts in the database")
            total.add_metric([], s.scalar(select(func.count(Account.id))) or 0)
            out.append(total)

            jobs = GaugeMetricFamily("cse_jobs", "Queue jobs by status", labels=["status"])
            counts = dict(s.execute(select(Job.status, func.count()).group_by(Job.status)).all())
            for status in ("queued", "running", "succeeded", "dead"):
                jobs.add_metric([status], counts.get(status, 0))
            out.append(jobs)
            oldest = s.scalar(select(func.min(Job.run_after)).where(Job.status == "queued"))
            age = GaugeMetricFamily(
                "cse_jobs_oldest_queued_age_seconds", "Age of the oldest due queued job"
            )
            now_dt = datetime.now(UTC)
            if oldest is not None:
                o = oldest if oldest.tzinfo else oldest.replace(tzinfo=UTC)
                age.add_metric([], max(0.0, (now_dt - o).total_seconds()))
            else:
                age.add_metric([], 0)
            out.append(age)

            last_ok = s.scalar(
                select(func.max(Run.finished_at)).where(Run.status.in_(("success", "partial")))
            )
            ts = GaugeMetricFamily(
                "cse_last_successful_run_timestamp_seconds",
                "Unix time of the last run that finished success/partial (0 = never)",
            )
            if last_ok is not None:
                lo = last_ok if last_ok.tzinfo else last_ok.replace(tzinfo=UTC)
                ts.add_metric([], lo.timestamp())
            else:
                ts.add_metric([], 0)
            out.append(ts)
            latest = s.scalar(select(Run).order_by(Run.id.desc()).limit(1))
            counts_run = (latest.counts or {}) if latest else {}
            attempted = counts_run.get("collected", 0) + counts_run.get("failed", 0)
            rate = GaugeMetricFamily(
                "cse_last_run_collect_error_ratio", "Failed/attempted accounts in the latest run"
            )
            rate.add_metric([], (counts_run.get("failed", 0) / attempted) if attempted else 0.0)
            out.append(rate)
        return out


def register_db_state(factory: sessionmaker[Session]) -> DbStateCollector:
    """Idempotent: replaces any earlier DbStateCollector (tests create many apps)."""
    for existing in list(REGISTRY._collector_to_names):  # noqa: SLF001
        if isinstance(existing, DbStateCollector):
            REGISTRY.unregister(existing)
    collector = DbStateCollector(factory)
    REGISTRY.register(collector)
    return collector


def render() -> bytes:
    return generate_latest(REGISTRY)


def observe_run(status: str, seconds: float, counts: dict[str, object]) -> None:
    """Fold one finished pipeline run's counts into the event counters."""

    def n(key: str) -> int:
        v = counts.get(key, 0)
        return int(v) if isinstance(v, int | float) else 0

    RUNS.labels(status).inc()
    RUN_DURATION.observe(seconds)
    COLLECT_ACCOUNTS.labels("collected").inc(n("collected"))
    COLLECT_ACCOUNTS.labels("failed").inc(n("failed"))
    SIGNALS.labels("added").inc(n("new_signals"))
    SIGNALS.labels("removed_stale").inc(n("stale_signals_removed"))
    SNAPSHOTS.inc(n("snapshots"))
    for kind, key in (
        ("request", "http_requests"),
        ("retry", "http_retries"),
        ("throttled_429", "http_throttled_429"),
        ("failure", "http_failures"),
    ):
        UPSTREAM_HTTP.labels(kind).inc(n(key))
    CRM_SYNC.labels("synced").inc(n("sync_synced"))
    CRM_SYNC.labels("failed").inc(n("sync_failed"))
    CRM_SYNC.labels("skipped").inc(n("sync_skipped_unchanged"))
    ALERTS_SENT.labels("hot_report").inc(1 if n("alerts_hot") else 0)
    ALERTS_SENT.labels("failure").inc(1 if counts.get("failure_alert_sent") else 0)
