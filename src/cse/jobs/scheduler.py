"""Scheduler loop: turns due `schedules` rows into queued jobs."""

from __future__ import annotations

import threading

from sqlalchemy.orm import Session, sessionmaker

from cse.db import session_scope
from cse.jobs.store import JobQueue
from cse.logging import get_logger

log = get_logger("scheduler")


def run_scheduler(
    factory: sessionmaker[Session], stop: threading.Event, interval: float = 15.0
) -> None:
    while not stop.is_set():
        try:
            with session_scope(factory) as s:
                ids = JobQueue(s).tick_schedules()
            if ids:
                log.info("scheduled_jobs_enqueued", job_ids=ids)
        except Exception as e:  # keep ticking through transient DB errors
            log.error("scheduler_error", error=str(e))
        stop.wait(interval)
