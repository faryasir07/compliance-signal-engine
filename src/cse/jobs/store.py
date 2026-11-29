"""Queue operations. All SQL for jobs/schedules lives here.

Claiming uses `SELECT ... FOR UPDATE SKIP LOCKED` (Postgres) followed by a conditional UPDATE,
so it stays correct on SQLite (no row locks) where a lost race simply returns nothing.
"""

from __future__ import annotations

import random
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from cse.models import Job, Schedule, utcnow


def _aware(dt: datetime) -> datetime:
    """SQLite drops tzinfo on read; every timestamp here is UTC."""
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


class PermanentError(Exception):
    """Raised by a handler when retrying cannot help: the job goes straight to the DLQ."""


def backoff_seconds(
    attempts: int,
    base: float = 30.0,
    cap: float = 3600.0,
    rng: Callable[[], float] = random.random,
) -> float:
    """Exponential backoff with +/-25% jitter; `attempts` is the number already made (>= 1)."""
    raw = min(cap, base * 2 ** max(0, attempts - 1))
    return raw * (0.75 + 0.5 * rng())


class JobQueue:
    def __init__(self, s: Session) -> None:
        self.s = s

    # -- producing ---------------------------------------------------------------------------
    def enqueue(
        self,
        kind: str,
        payload: dict[str, Any] | None = None,
        *,
        dedupe_key: str | None = None,
        max_attempts: int = 3,
        run_after: datetime | None = None,
    ) -> tuple[Job, bool]:
        """Insert a job. With a dedupe key, an already active job is returned (created=False)."""
        job = Job(
            kind=kind,
            payload=payload or {},
            max_attempts=max_attempts,
            run_after=run_after or utcnow(),
            active_key=dedupe_key,
        )
        try:
            with self.s.begin_nested():
                self.s.add(job)
                self.s.flush()
            return job, True
        except IntegrityError:
            existing = self.s.scalar(select(Job).where(Job.active_key == dedupe_key))
            if existing is None:  # pragma: no cover - key freed between the two statements
                raise
            return existing, False

    # -- consuming ---------------------------------------------------------------------------
    def claim(
        self, worker_id: str, lease_seconds: float, now: datetime | None = None
    ) -> Job | None:
        now = now or utcnow()
        for _ in range(3):
            stmt = (
                select(Job)
                .where(Job.status == "queued", Job.run_after <= now)
                .order_by(Job.run_after, Job.id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            job = self.s.scalar(stmt)
            if job is None:
                return None
            res = self.s.execute(
                update(Job)
                .where(Job.id == job.id, Job.status == "queued")
                .values(
                    status="running",
                    attempts=Job.attempts + 1,
                    locked_by=worker_id,
                    lease_expires_at=now + timedelta(seconds=lease_seconds),
                )
            )
            if res.rowcount == 1:  # type: ignore[attr-defined]
                self.s.refresh(job)
                return job
            self.s.expire(job)  # lost the race (SQLite); look at the next row
        return None

    def heartbeat(self, job_id: int, worker_id: str, lease_seconds: float) -> bool:
        res = self.s.execute(
            update(Job)
            .where(Job.id == job_id, Job.status == "running", Job.locked_by == worker_id)
            .values(lease_expires_at=utcnow() + timedelta(seconds=lease_seconds))
        )
        return res.rowcount == 1  # type: ignore[attr-defined]

    def _owned(self, job_id: int, worker_id: str) -> Job | None:
        return self.s.scalar(
            select(Job)
            .where(Job.id == job_id, Job.status == "running", Job.locked_by == worker_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    def complete(self, job_id: int, worker_id: str, result: dict[str, Any] | None = None) -> bool:
        job = self._owned(job_id, worker_id)
        if job is None:
            return False  # lease was lost and the job re-queued/reaped: do not overwrite
        job.status, job.result, job.finished_at = "succeeded", result, utcnow()
        job.active_key = job.locked_by = job.lease_expires_at = None
        self.s.flush()
        return True

    def fail(
        self,
        job_id: int,
        worker_id: str,
        error: str,
        *,
        permanent: bool = False,
        now: datetime | None = None,
    ) -> str | None:
        """Retry with backoff, or dead-letter when attempts are exhausted. Returns the status."""
        job = self._owned(job_id, worker_id)
        return None if job is None else self._release(job, error, permanent, now or utcnow())

    def _release(self, job: Job, error: str, permanent: bool, now: datetime) -> str:
        job.last_error = error[:2000]
        job.locked_by = job.lease_expires_at = None
        if permanent or job.attempts >= job.max_attempts:
            job.status, job.finished_at, job.active_key = "dead", now, None
        else:
            job.status = "queued"
            job.run_after = now + timedelta(seconds=backoff_seconds(job.attempts))
        self.s.flush()
        return job.status

    def reap_expired(self, now: datetime | None = None) -> int:
        """Jobs whose worker vanished (lease expired) count as a failed attempt."""
        now = now or utcnow()
        stale = self.s.scalars(
            select(Job)
            .where(Job.status == "running", Job.lease_expires_at < now)
            .with_for_update(skip_locked=True)
        ).all()
        for job in stale:
            self._release(job, "lease expired (worker died or hung)", False, now)
        return len(stale)

    # -- dead-letter queue -------------------------------------------------------------------
    def dead(self, limit: int = 50) -> Sequence[Job]:
        return self.s.scalars(
            select(Job).where(Job.status == "dead").order_by(Job.id.desc()).limit(limit)
        ).all()

    def requeue_dead(self, job_id: int) -> Job | None:
        job = self.s.get(Job, job_id)
        if job is None or job.status != "dead":
            return None
        job.status, job.attempts, job.run_after = "queued", 0, utcnow()
        job.finished_at = None
        job.active_key = f"requeue:{job.id}"
        self.s.flush()
        return job

    # -- introspection -----------------------------------------------------------------------
    def get(self, job_id: int) -> Job | None:
        return self.s.get(Job, job_id)

    def stats(self) -> dict[str, Any]:
        counts = dict(self.s.execute(select(Job.status, func.count()).group_by(Job.status)).all())
        oldest = self.s.scalar(select(func.min(Job.run_after)).where(Job.status == "queued"))
        return {
            **{k: counts.get(k, 0) for k in ("queued", "running", "succeeded", "dead")},
            "oldest_queued_at": oldest,
        }

    # -- schedules ---------------------------------------------------------------------------
    def upsert_schedule(
        self,
        name: str,
        kind: str,
        interval_seconds: int,
        payload: dict[str, Any] | None = None,
        start: datetime | None = None,
    ) -> Schedule:
        sch = self.s.scalar(select(Schedule).where(Schedule.name == name))
        if sch is None:
            sch = Schedule(name=name, kind=kind, interval_seconds=interval_seconds)
            sch.next_run_at = start or utcnow()
            self.s.add(sch)
        sch.kind, sch.interval_seconds, sch.payload = kind, interval_seconds, payload or {}
        self.s.flush()
        return sch

    def schedules(self) -> Sequence[Schedule]:
        return self.s.scalars(select(Schedule).order_by(Schedule.name)).all()

    def tick_schedules(self, now: datetime | None = None) -> list[int]:
        """Enqueue a job for every due schedule. Safe to run from several schedulers at once."""
        now = now or utcnow()
        due = self.s.scalars(
            select(Schedule)
            .where(Schedule.enabled.is_(True), Schedule.next_run_at <= now)
            .with_for_update(skip_locked=True)
        ).all()
        out: list[int] = []
        for sch in due:
            old = sch.next_run_at
            nxt = _aware(old) + timedelta(seconds=sch.interval_seconds)
            if nxt <= now:  # long downtime: skip missed slots instead of firing a burst
                nxt = now + timedelta(seconds=sch.interval_seconds)
            won = self.s.execute(
                update(Schedule)
                .where(Schedule.id == sch.id, Schedule.next_run_at == old)
                .values(next_run_at=nxt)
            )
            if won.rowcount != 1:  # type: ignore[attr-defined]
                continue
            # dedupe on the schedule name: a slow run never piles up behind itself
            job, created = self.enqueue(sch.kind, dict(sch.payload), dedupe_key=f"sched:{sch.name}")
            if created:
                out.append(job.id)
        return out
