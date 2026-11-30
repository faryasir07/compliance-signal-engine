"""Orchestrates a full run: collect -> score -> sync -> alert, recorded in the runs table."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from cse import metrics
from cse.alerts import AlertSink, build_sinks
from cse.config import Settings
from cse.crm import CRM, build_crm
from cse.db import session_scope
from cse.http import PoliteClient
from cse.logging import bind_run, clear_context, get_logger
from cse.repositories import RunRepo
from cse.scoring import ScorerChain, build_chain
from cse.services import alerting
from cse.services.collect import collect
from cse.services.score import score_accounts
from cse.services.sync import sync_crm

log = get_logger("pipeline")


def default_client_factory(settings: Settings) -> Callable[[], PoliteClient]:
    return lambda: PoliteClient(
        settings.user_agent,
        timeout=settings.http_timeout,
        max_retries=settings.http_max_retries,
        concurrency_per_host=settings.http_concurrency_per_host,
        min_interval=settings.http_min_interval,
        resolve_check=True,  # refuse hosts that resolve to private/loopback/link-local addresses
    )


@dataclass
class Deps:
    settings: Settings
    client_factory: Callable[[], PoliteClient]
    chain: ScorerChain
    crm: CRM
    sinks: list[AlertSink] = field(default_factory=list)

    @classmethod
    def from_settings(cls, settings: Settings, use_llm: bool = True) -> Deps:
        return cls(
            settings,
            default_client_factory(settings),
            build_chain(settings, use_llm),
            build_crm(settings),
            build_sinks(settings),
        )


def create_run(factory: sessionmaker[Session], kind: str = "pipeline") -> int:
    with session_scope(factory) as s:
        return RunRepo(s).start(kind).id


def execute_run(
    factory: sessionmaker[Session],
    deps: Deps,
    run_id: int,
    *,
    limit: int | None = None,
    enrich: bool = True,
    llm_top_n: int | None = None,
    steps: tuple[str, ...] = ("collect", "score", "sync", "alert"),
) -> dict[str, Any]:
    bind_run(run_id)
    counts: dict[str, Any] = {}
    errors: list[str] = []
    status = "success"
    st = deps.settings
    top_n = st.llm_top_n if llm_top_n is None else llm_top_n
    started = time.perf_counter()
    try:
        for step in steps:
            with metrics.STEP_DURATION.labels(step).time(), session_scope(factory) as s:
                if step == "collect":
                    c, errs = collect(
                        s,
                        deps.client_factory,
                        limit=limit,
                        enrich=enrich,
                        concurrency=st.collect_concurrency,
                        snapshot_min_interval=st.snapshot_min_interval,
                    )
                    counts.update(c)
                    errors += errs
                elif step == "score":
                    counts.update(
                        {f"score_{k}": v for k, v in score_accounts(s, deps.chain, top_n).items()}
                    )
                elif step == "sync":
                    counts.update({f"sync_{k}": v for k, v in sync_crm(s, deps.crm).items()})
                elif step == "alert":
                    report = alerting.build_report(s, run_id)
                    counts["alerts_hot"] = len(report.items)
                    counts["alert_sinks"] = alerting.send_report(report, deps.sinks)
            log.info("step_done", step=step)
        if errors:
            status = "partial"
    except Exception as e:
        status = "failed"
        errors.insert(0, f"{type(e).__name__}: {e}")
        log.error("run_failed", error=str(e))
    with session_scope(factory) as s:
        runs = RunRepo(s)
        run = runs.get(run_id)
        if run is None:
            raise RuntimeError(f"run #{run_id} vanished before it could be finished")
        runs.finish(run, status, counts, errors)
        alerted = alerting.alert_on_failure(run, deps.sinks, st.error_rate_alert)
        counts["failure_alert_sent"] = alerted
        run.counts = dict(counts)
    metrics.observe_run(status, time.perf_counter() - started, counts)
    clear_context()
    return {"run_id": run_id, "status": status, "counts": counts, "errors": errors[:10]}
