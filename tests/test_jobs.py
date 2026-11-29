from __future__ import annotations

import threading
from datetime import timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker
from typer.testing import CliRunner

from cse.cli import app as cli_app
from cse.config import Settings
from cse.db import session_scope
from cse.jobs import JobQueue, PermanentError, Worker, backoff_seconds
from cse.jobs.handlers import build_handlers, pipeline_handler
from cse.jobs.scheduler import run_scheduler
from cse.models import Job, Run, utcnow


def _worker(factory: sessionmaker[Session], handlers, wid: str = "w1", lease: float = 60.0):
    return Worker(factory, handlers, worker_id=wid, lease_seconds=lease, poll_interval=0.01)


def _job(factory: sessionmaker[Session], job_id: int) -> Job:
    with session_scope(factory) as s:
        j = s.get(Job, job_id)
        assert j is not None
        s.expunge(j)
        return j


def _enqueue(factory, kind="echo", payload=None, **kw) -> int:
    with session_scope(factory) as s:
        return JobQueue(s).enqueue(kind, payload, **kw)[0].id


def _make_due(factory, job_id: int) -> None:
    with session_scope(factory) as s:
        j = s.get(Job, job_id)
        assert j is not None
        j.run_after = utcnow() - timedelta(seconds=1)


def test_backoff_grows_and_is_capped():
    mid = lambda: 0.5  # noqa: E731  (jitter factor == 1.0)
    assert backoff_seconds(1, rng=mid) == 30
    assert backoff_seconds(2, rng=mid) == 60
    assert backoff_seconds(3, rng=mid) == 120
    assert backoff_seconds(20, rng=mid) == 3600
    assert (
        backoff_seconds(1, rng=lambda: 0.0) == 22.5 and backoff_seconds(1, rng=lambda: 1.0) == 37.5
    )


def test_enqueue_dedupes_active_jobs_only(factory):
    with session_scope(factory) as s:
        q = JobQueue(s)
        a, created_a = q.enqueue("echo", dedupe_key="k")
        b, created_b = q.enqueue("echo", dedupe_key="k")
        assert created_a and not created_b and a.id == b.id
    w = _worker(factory, {"echo": lambda p: {"ok": True}})
    assert w.run_once() is True
    # once the first job is terminal the key is free again
    with session_scope(factory) as s:
        _, created = JobQueue(s).enqueue("echo", dedupe_key="k")
        assert created


def test_worker_runs_job_and_stores_result(factory):
    jid = _enqueue(factory, payload={"n": 3})
    w = _worker(factory, {"echo": lambda p: {"got": p["n"]}})
    assert w.run_once() is True
    j = _job(factory, jid)
    assert (j.status, j.result, j.attempts, j.locked_by, j.active_key) == (
        "succeeded",
        {"got": 3},
        1,
        None,
        None,
    )
    assert w.run_once() is False  # queue drained


def test_future_jobs_are_not_claimed(factory):
    _enqueue(factory, run_after=utcnow() + timedelta(hours=1))
    assert _worker(factory, {"echo": lambda p: None}).run_once() is False


def test_failure_retries_with_backoff_then_dead_letters(factory):
    calls: list[int] = []

    def boom(_: dict) -> None:
        calls.append(1)
        raise RuntimeError("upstream down")

    jid = _enqueue(factory, max_attempts=3)
    w = _worker(factory, {"echo": boom})
    for attempt in (1, 2):
        assert w.run_once() is True
        j = _job(factory, jid)
        assert j.status == "queued" and j.attempts == attempt
        assert j.last_error == "RuntimeError: upstream down"
        assert j.run_after.replace(tzinfo=None) > utcnow().replace(tzinfo=None)  # backoff applied
        assert w.run_once() is False  # not due yet
        _make_due(factory, jid)
    assert w.run_once() is True
    j = _job(factory, jid)
    assert (j.status, j.attempts, j.active_key) == ("dead", 3, None)
    assert j.finished_at is not None and len(calls) == 3
    with session_scope(factory) as s:
        assert [d.id for d in JobQueue(s).dead()] == [jid]
        assert JobQueue(s).stats()["dead"] == 1


def test_permanent_error_and_unknown_kind_skip_retries(factory):
    def bad(_: dict) -> None:
        raise PermanentError("bad payload")

    a = _enqueue(factory, "bad", max_attempts=5)
    b = _enqueue(factory, "nobody-handles-this", max_attempts=5)
    w = _worker(factory, {"bad": bad})
    assert w.run_once() and w.run_once()
    ja, jb = _job(factory, a), _job(factory, b)
    assert ja.status == jb.status == "dead" and ja.attempts == jb.attempts == 1
    assert "bad payload" in (ja.last_error or "") and "no handler" in (jb.last_error or "")


def test_requeue_dead_letter_gives_fresh_attempts(factory):
    jid = _enqueue(factory, "bad", max_attempts=1)
    w = _worker(factory, {"bad": lambda p: 1 / 0})
    w.run_once()
    assert _job(factory, jid).status == "dead"
    with session_scope(factory) as s:
        assert JobQueue(s).requeue_dead(jid) is not None
        assert JobQueue(s).requeue_dead(jid + 99) is None
    j = _job(factory, jid)
    assert (j.status, j.attempts) == ("queued", 0)
    w.handlers["bad"] = lambda p: {"fixed": True}
    w.run_once()
    assert _job(factory, jid).status == "succeeded"


def test_expired_lease_is_reaped_and_late_result_is_discarded(factory):
    jid = _enqueue(factory, max_attempts=3)
    with session_scope(factory) as s:
        job = JobQueue(s).claim("dead-worker", lease_seconds=-1)  # lease already expired
        assert job is not None and job.status == "running"
    with session_scope(factory) as s:
        assert JobQueue(s).reap_expired() == 1
    j = _job(factory, jid)
    assert j.status == "queued" and "lease expired" in (j.last_error or "")
    # the zombie worker finishes late: its completion must not overwrite anything
    with session_scope(factory) as s:
        assert JobQueue(s).complete(jid, "dead-worker", {"late": True}) is False
    assert _job(factory, jid).status == "queued"


def test_reaped_job_goes_to_dlq_when_attempts_exhausted(factory):
    jid = _enqueue(factory, max_attempts=1)
    with session_scope(factory) as s:
        JobQueue(s).claim("w", lease_seconds=-1)
    with session_scope(factory) as s:
        JobQueue(s).reap_expired()
    assert _job(factory, jid).status == "dead"


def test_heartbeat_extends_only_for_the_owner(factory):
    jid = _enqueue(factory)
    with session_scope(factory) as s:
        assert JobQueue(s).claim("owner", 1) is not None
    with session_scope(factory) as s:
        q = JobQueue(s)
        assert q.heartbeat(jid, "owner", 600) is True
        assert q.heartbeat(jid, "intruder", 600) is False


def test_concurrent_workers_never_double_process(factory):
    ids = [_enqueue(factory, payload={"i": i}) for i in range(24)]
    lock = threading.Lock()
    seen: list[int] = []

    def handle(p: dict) -> dict:
        with lock:
            seen.append(p["i"])
        return {}

    handlers = {"echo": handle}
    stop = threading.Event()
    workers = [_worker(factory, handlers, wid=f"w{i}") for i in range(4)]
    threads = [
        threading.Thread(target=w.run_forever, args=(stop,), kwargs={"max_jobs": 24})
        for w in workers
    ]
    for t in threads:
        t.start()
    deadline = utcnow() + timedelta(seconds=90)  # generous: CI runners and SQLite writes are slow
    while utcnow() < deadline:
        with session_scope(factory) as s:
            if JobQueue(s).stats()["succeeded"] == 24:
                break
        stop.wait(0.05)
    stop.set()
    for t in threads:
        t.join(timeout=10)
    assert sorted(seen) == list(range(24)), f"handled {sorted(seen)}"  # exactly once each
    with session_scope(factory) as s:
        assert s.scalar(select(func.max(Job.attempts))) == 1
    assert all(_job(factory, i).status == "succeeded" for i in ids)


def test_scheduler_enqueues_once_per_slot_and_does_not_pile_up(factory):
    t0 = utcnow()
    with session_scope(factory) as s:
        q = JobQueue(s)
        q.upsert_schedule("daily", "echo", 3600, {"x": 1}, start=t0 - timedelta(seconds=5))
        first = q.tick_schedules(t0)
        again = q.tick_schedules(t0)  # same slot: nothing due any more
        assert len(first) == 1 and again == []
        nxt = q.schedules()[0].next_run_at
        assert nxt.replace(tzinfo=None) == (t0 - timedelta(seconds=5) + timedelta(hours=1)).replace(
            tzinfo=None
        )
        # next slot arrives but the previous job is still queued: skipped, no pile-up
        assert q.tick_schedules(t0 + timedelta(hours=1, seconds=1)) == []
    with session_scope(factory) as s:
        assert s.scalar(select(func.count(Job.id))) == 1


def test_scheduler_skips_missed_slots_after_downtime(factory):
    t0 = utcnow()
    with session_scope(factory) as s:
        q = JobQueue(s)
        q.upsert_schedule("hourly", "echo", 3600, start=t0 - timedelta(hours=10))
        assert len(q.tick_schedules(t0)) == 1
        nxt = q.schedules()[0].next_run_at
        assert nxt.replace(tzinfo=None) == (t0 + timedelta(hours=1)).replace(tzinfo=None)


def test_run_scheduler_loop_stops_cleanly(factory):
    with session_scope(factory) as s:
        JobQueue(s).upsert_schedule("now", "echo", 3600)
    stop = threading.Event()
    t = threading.Thread(target=run_scheduler, args=(factory, stop, 0.05))
    t.start()
    for _ in range(100):
        with session_scope(factory) as s:
            if JobQueue(s).stats()["queued"]:
                break
        stop.wait(0.05)
    stop.set()
    t.join(timeout=5)
    assert not t.is_alive()
    with session_scope(factory) as s:
        assert JobQueue(s).stats()["queued"] == 1


def test_pipeline_handler_runs_pipeline_and_retries_on_failed_run(seeded, settings):
    calls: list[dict] = []

    class FakeDeps:
        pass

    def fake_execute(factory, deps, run_id, **kw):
        calls.append(kw)
        return {"run_id": run_id, "status": "success", "counts": {}, "errors": []}

    import cse.jobs.handlers as h

    orig = h.execute_run
    h.execute_run = fake_execute  # type: ignore[assignment]
    try:
        handler = pipeline_handler(seeded, lambda use_llm: FakeDeps())  # type: ignore[arg-type,return-value]
        out = handler({"limit": 5, "rules_only": True, "seed": False})
        assert out["status"] == "success" and calls[0]["limit"] == 5 and calls[0]["llm_top_n"] == 0
        with session_scope(seeded) as s:
            assert s.scalar(select(func.count(Run.id))) == 1
        with pytest.raises(PermanentError):
            handler({"surprise": 1})
        h.execute_run = lambda *a, **k: {"status": "failed", "errors": ["boom"]}  # type: ignore[assignment]
        with pytest.raises(h.PipelineJobFailed):
            handler({"seed": False})
    finally:
        h.execute_run = orig


def test_build_handlers_registers_pipeline(settings: Settings, factory):
    assert set(build_handlers(settings, factory)) == {"pipeline", "warehouse_refresh"}


def test_queue_endpoints_and_cli(settings, factory, monkeypatch):
    from fastapi.testclient import TestClient

    from cse.api.app import create_app

    jid = _enqueue(factory, "bad", max_attempts=1)
    _worker(factory, {"bad": lambda p: 1 / 0}).run_once()
    client = TestClient(create_app(settings, factory))
    assert client.get("/queue").json()["dead"] == 1
    assert client.get("/queue/dead").json()[0]["id"] == jid

    monkeypatch.setenv("CSE_DATABASE_URL", settings.database_url)
    from cse.config import get_settings

    get_settings.cache_clear()
    runner = CliRunner()
    r = runner.invoke(cli_app, ["enqueue", "--rules-only", "--limit", "3"])
    assert r.exit_code == 0 and '"created": true' in r.output
    r = runner.invoke(cli_app, ["enqueue"])
    assert '"created": false' in r.output  # deduplicated
    r = runner.invoke(cli_app, ["schedule", "daily", "--every-minutes", "60", "--rules-only"])
    assert r.exit_code == 0 and "daily" in r.output
    assert "daily" in runner.invoke(cli_app, ["queue"]).output
    assert str(jid) in runner.invoke(cli_app, ["dlq"]).output
    assert f'"requeued": {jid}' in runner.invoke(cli_app, ["dlq", "--requeue", str(jid)]).output
    get_settings.cache_clear()
