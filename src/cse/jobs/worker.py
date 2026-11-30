"""Worker loop: claim -> run handler (with lease heartbeat) -> complete / retry / dead-letter."""

from __future__ import annotations

import os
import socket
import threading
import time
from collections.abc import Callable
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from cse import metrics
from cse.db import session_scope
from cse.jobs.store import JobQueue, PermanentError
from cse.logging import get_logger

log = get_logger("worker")
Handler = Callable[[dict[str, Any]], dict[str, Any] | None]


class Worker:
    def __init__(
        self,
        factory: sessionmaker[Session],
        handlers: dict[str, Handler],
        *,
        worker_id: str | None = None,
        lease_seconds: float = 900.0,
        poll_interval: float = 2.0,
        reap_interval: float = 30.0,
    ) -> None:
        self.factory = factory
        self.handlers = handlers
        self.worker_id = worker_id or f"{socket.gethostname()}-{os.getpid()}"
        self.lease = lease_seconds
        self.poll = poll_interval
        self.reap_interval = reap_interval
        self._last_reap = float("-inf")  # first iteration always checks for dead workers

    def _heartbeat(self, job_id: int, stop: threading.Event) -> None:
        while not stop.wait(self.lease / 3):
            try:
                with session_scope(self.factory) as s:
                    if not JobQueue(s).heartbeat(job_id, self.worker_id, self.lease):
                        return  # lease lost; the result will be discarded
            except Exception as e:  # never let the heartbeat thread crash the worker
                log.warning("heartbeat_failed", job_id=job_id, error=str(e))

    def run_once(self) -> bool:
        """Process at most one job. Returns True if a job was claimed."""
        with session_scope(self.factory) as s:
            q = JobQueue(s)
            reaped = 0
            if time.monotonic() - self._last_reap >= self.reap_interval:
                # scanning for expired leases on every job costs a query per job; periodic is enough
                reaped = q.reap_expired()
                self._last_reap = time.monotonic()
            job = q.claim(self.worker_id, self.lease)
            claimed = None if job is None else (job.id, job.kind, dict(job.payload), job.attempts)
        if reaped:
            log.warning("reaped_expired_jobs", count=reaped)
        if claimed is None:
            return False
        job_id, kind, payload, attempt = claimed
        log.info("job_start", job_id=job_id, kind=kind, attempt=attempt)
        handler = self.handlers.get(kind)
        stop = threading.Event()
        hb = threading.Thread(target=self._heartbeat, args=(job_id, stop), daemon=True)
        hb.start()
        result: dict[str, Any] | None = None
        error, permanent = "", False
        t0 = time.perf_counter()
        try:
            if handler is None:
                raise PermanentError(f"no handler registered for kind {kind!r}")
            result = handler(payload)
        except PermanentError as e:
            error, permanent = f"PermanentError: {e}", True
        except Exception as e:
            error = f"{type(e).__name__}: {e}"
        finally:
            stop.set()
            hb.join(timeout=5)
            metrics.JOB_DURATION.labels(kind).observe(time.perf_counter() - t0)
        with session_scope(self.factory) as s:
            q = JobQueue(s)
            if error:
                status = q.fail(job_id, self.worker_id, error, permanent=permanent)
            else:
                status = "succeeded" if q.complete(job_id, self.worker_id, result) else None
        metrics.JOBS_FINISHED.labels(
            kind, {"queued": "retry"}.get(status or "", status or "lost_lease")
        ).inc()
        log.info("job_end", job_id=job_id, kind=kind, status=status, error=error or None)
        return True

    def run_forever(self, stop: threading.Event, max_jobs: int | None = None) -> int:
        done = 0
        while not stop.is_set() and (max_jobs is None or done < max_jobs):
            try:
                busy = self.run_once()
            except Exception as e:  # DB hiccup: back off and keep the worker alive
                log.error("worker_loop_error", error=str(e))
                busy = False
            if busy:
                done += 1
            else:
                stop.wait(self.poll)
        return done
