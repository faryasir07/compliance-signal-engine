"""Refresh the DuckDB warehouse from the operational database.

A refresh rebuilds everything into `<path>.tmp`, validates row counts against the source, and only
then swaps it into place with `os.replace`, so a reader never sees a half-built file and a failed
refresh leaves the previous warehouse untouched.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import duckdb
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from cse.logging import get_logger
from cse.models import (
    Account,
    AccountSnapshot,
    Contact,
    Feedback,
    InboundLead,
    Job,
    Run,
    Score,
    Signal,
    utcnow,
)
from cse.warehouse.schema import TABLES, VIEWS

log = get_logger("warehouse")
CHUNK = 500  # rows per INSERT statement (x columns = bound parameters)
SCHEMA_VERSION = "1"


class WarehouseError(RuntimeError):
    pass


SOURCES: dict[str, Any] = {
    "dim_account": Account,
    "dim_contact_role": Contact,
    "fact_score": Score,
    "fact_signal": Signal,
    "fact_snapshot": AccountSnapshot,
    "fact_run": Run,
    "fact_job": Job,
    "fact_inbound_lead": InboundLead,
    "fact_feedback": Feedback,
}


def _remove_stale_tmp(target: Path, max_age_s: float = 3600.0) -> None:
    """Delete temp builds abandoned by a crashed refresh (older than an hour; never a live one)."""
    now = time.time()
    for f in target.parent.glob(f"{target.name}.*.tmp*"):
        try:
            if now - f.stat().st_mtime > max_age_s:
                f.unlink(missing_ok=True)
        except OSError:
            pass


def _discard(tmp: Path) -> None:
    """Remove this refresh's own temp build (and its WAL), never anyone else's."""
    for leftover in (tmp, tmp.with_name(tmp.name + ".wal")):
        leftover.unlink(missing_ok=True)


def _clean_url(url: str | None) -> str | None:
    """Drop query string and fragment: ATS links can carry tracking or referral tokens."""
    if not url:
        return url
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def _ts(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.astimezone(UTC).replace(tzinfo=None) if dt.tzinfo else dt


def _duration(run: Run) -> float | None:
    if run.finished_at is None or run.started_at is None:
        return None
    a = run.started_at if run.started_at.tzinfo else run.started_at.replace(tzinfo=UTC)
    b = run.finished_at if run.finished_at.tzinfo else run.finished_at.replace(tzinfo=UTC)
    return round((b - a).total_seconds(), 3)


def _rows(session: Session) -> dict[str, Iterator[tuple[Any, ...]]]:
    """Source rows per warehouse table. Free text is deliberately not selected."""

    def stream(model: Any) -> Iterable[Any]:
        return session.execute(select(model).execution_options(yield_per=CHUNK)).scalars()

    return {
        "dim_account": (
            (
                a.id,
                a.domain,
                a.name,
                a.country,
                a.industry,
                a.ats,
                a.job_count or 0,
                a.has_security_txt,
                a.has_trust_page,
                _ts(a.last_collected_at),
                _ts(a.created_at),
            )
            for a in stream(Account)
        ),
        "dim_contact_role": ((c.account_id, c.role, c.persona) for c in stream(Contact)),
        "fact_score": (
            (
                s.id,
                s.account_id,
                s.score,
                s.tier,
                s.scorer,
                ",".join(s.frameworks or []),
                len(s.reasons or []),
                _ts(s.created_at),
            )
            for s in stream(Score)
        ),
        "fact_signal": (
            (
                g.id,
                g.account_id,
                g.type,
                g.framework,
                _clean_url(g.evidence_url),
                _ts(g.detected_at),
            )
            for g in stream(Signal)
        ),
        "fact_snapshot": (
            (
                n.id,
                n.account_id,
                _ts(n.taken_at),
                n.job_count,
                len(n.security_titles or []),
                json.dumps(n.framework_counts or {}),
                n.enterprise_mentions,
                n.has_security_txt,
                n.has_trust_page,
            )
            for n in stream(AccountSnapshot)
        ),
        "fact_run": (
            (
                r.id,
                r.kind,
                _ts(r.started_at),
                _ts(r.finished_at),
                r.status,
                _duration(r),
                json.dumps(r.counts or {}),
                len(r.errors or []),
            )
            for r in stream(Run)
        ),
        "fact_job": (
            (j.id, j.kind, j.status, j.attempts, _ts(j.created_at), _ts(j.finished_at))
            for j in stream(Job)
        ),
        "fact_feedback": (  # never the note
            (f.id, f.account_id, f.label, f.tier_at_time, f.scorer, f.source, _ts(f.created_at))
            for f in stream(Feedback)
        ),
        "fact_inbound_lead": (
            (x.id, x.account_id, x.score, x.routed_to, _ts(x.created_at))  # never the payload
            for x in stream(InboundLead)
        ),
    }


def _flush(con: duckdb.DuckDBPyConnection, table: str, batch: list[tuple[Any, ...]]) -> None:
    """One multi-row INSERT per batch: orders of magnitude faster than `executemany`."""
    width = len(batch[0])
    group = "(" + ",".join("?" * width) + ")"
    con.execute(
        f"INSERT INTO {table} VALUES " + ",".join([group] * len(batch)),  # nosec B608 - table is an internal constant, values are bound
        [v for row in batch for v in row],
    )


def _insert(con: duckdb.DuckDBPyConnection, table: str, rows: Iterable[tuple[Any, ...]]) -> int:
    n = 0
    batch: list[tuple[Any, ...]] = []
    for row in rows:
        batch.append(row)
        if len(batch) >= CHUNK:
            _flush(con, table, batch)
            n += len(batch)
            batch = []
    if batch:
        _flush(con, table, batch)
        n += len(batch)
    return n


def refresh_warehouse(session: Session, path: str | Path) -> dict[str, Any]:
    """Rebuild the warehouse at `path`. Returns row counts per table and the elapsed seconds."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    # one private temp file per refresh: concurrent refreshes never touch each other's build
    tmp = target.with_name(f"{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    _remove_stale_tmp(target)
    started = time.perf_counter()
    counts: dict[str, int] = {}
    con = duckdb.connect(str(tmp))
    try:
        for ddl in TABLES.values():
            con.execute(ddl)
        for table, rows in _rows(session).items():
            counts[table] = _insert(con, table, rows)
        for name, sql in VIEWS.items():
            con.execute(f"CREATE VIEW {name} AS {sql}")
        for table, model in SOURCES.items():  # validate against the SOURCE before the swap
            expected = session.scalar(select(func.count()).select_from(model)) or 0
            got = con.execute(f"SELECT count(*) FROM {table}").fetchone()  # nosec B608 - constant table names
            if got is None or got[0] != expected or counts[table] != expected:
                raise WarehouseError(
                    f"{table}: source has {expected} rows, wrote {counts[table]}, table holds {got}"
                )
        seconds = round(time.perf_counter() - started, 3)
        con.executemany(
            "INSERT INTO meta VALUES (?, ?)",
            [
                ("refreshed_at", utcnow().isoformat()),
                ("schema_version", SCHEMA_VERSION),
                ("row_counts", json.dumps(counts)),
                ("refresh_seconds", str(seconds)),
            ],
        )
        con.execute("CHECKPOINT")
    except Exception:
        con.close()
        _discard(tmp)
        raise
    con.close()
    try:
        os.replace(tmp, target)
    except PermissionError as e:  # a reader holds the old file open (Windows)
        _discard(tmp)
        raise WarehouseError(f"cannot replace {target}: it is open in another process") from e
    log.info("warehouse_refreshed", path=str(target), seconds=seconds, rows=sum(counts.values()))
    return {"path": str(target), "seconds": seconds, "rows": counts}
