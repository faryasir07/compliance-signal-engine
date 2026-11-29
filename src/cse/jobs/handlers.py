"""Job handlers: thin adapters from queue payloads to services."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from cse.config import Settings
from cse.db import session_scope
from cse.jobs.store import JobQueue, PermanentError
from cse.services.pipeline import Deps, create_run, execute_run
from cse.services.seed import load_seed
from cse.warehouse import refresh_warehouse

SEED_PATH = Path("seeds/companies.csv")
PIPELINE_KEYS = {"limit", "llm_top", "rules_only", "no_enrich", "seed"}


class PipelineJobFailed(RuntimeError):
    """The pipeline run ended `failed`: retryable (the next attempt starts a fresh run)."""


def pipeline_handler(
    factory: sessionmaker[Session], deps_factory: Callable[[bool], Deps]
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    def handle(payload: dict[str, Any]) -> dict[str, Any]:
        unknown = set(payload) - PIPELINE_KEYS
        if unknown:
            raise PermanentError(f"unknown payload keys: {sorted(unknown)}")
        rules_only = bool(payload.get("rules_only", False))
        if payload.get("seed", True) and SEED_PATH.exists():
            with session_scope(factory) as s:
                load_seed(s, SEED_PATH)
        deps = deps_factory(not rules_only)
        run_id = create_run(factory)
        result = execute_run(
            factory,
            deps,
            run_id,
            limit=payload.get("limit"),
            enrich=not payload.get("no_enrich", False),
            llm_top_n=0 if rules_only else payload.get("llm_top"),
        )
        if result["status"] == "failed":
            raise PipelineJobFailed(f"run #{run_id} failed: {result['errors'][:1]}")
        # keep the analytics warehouse fresh; deduplicated, so overlapping runs queue one refresh
        with session_scope(factory) as s:
            JobQueue(s).enqueue("warehouse_refresh", dedupe_key="warehouse")
        return {"run_id": run_id, "status": result["status"]}

    return handle


def warehouse_handler(
    factory: sessionmaker[Session], path: str
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    def handle(payload: dict[str, Any]) -> dict[str, Any]:
        if payload:
            raise PermanentError(f"unknown payload keys: {sorted(payload)}")
        with session_scope(factory) as s:
            out = refresh_warehouse(s, path)
        return {"rows": sum(out["rows"].values()), "seconds": out["seconds"]}

    return handle


def build_handlers(
    settings: Settings, factory: sessionmaker[Session]
) -> dict[str, Callable[[dict[str, Any]], dict[str, Any] | None]]:
    return {
        "pipeline": pipeline_handler(
            factory, lambda use_llm: Deps.from_settings(settings, use_llm)
        ),
        "warehouse_refresh": warehouse_handler(factory, settings.warehouse_path),
    }
