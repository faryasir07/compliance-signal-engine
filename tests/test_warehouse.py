from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import duckdb
import pytest
from typer.testing import CliRunner

import cse.warehouse.export as export_mod
from cse.cli import app as cli_app
from cse.config import get_settings
from cse.db import session_scope
from cse.jobs import JobQueue, PermanentError
from cse.jobs.handlers import build_handlers, warehouse_handler
from cse.models import (
    AccountSnapshot,
    Contact,
    InboundLead,
    Run,
    Score,
    Signal,
)
from cse.repositories import AccountRepo
from cse.warehouse import NAMED, UnsafeSql, WarehouseError, refresh_warehouse, run_named, run_select
from cse.warehouse.queries import assert_read_only, connect_readonly

D1 = datetime(2026, 3, 1, 9, 0, tzinfo=UTC)
D2 = D1 + timedelta(days=1)
D3 = D1 + timedelta(days=2)


def _score(acc_id, score, tier, scorer, at):
    return Score(
        account_id=acc_id,
        score=score,
        tier=tier,
        frameworks=["SOC 2"],
        reasons=["r1", "r2"],
        next_action="n",
        scorer=scorer,
        input_hash="h",
        created_at=at,
    )


@pytest.fixture
def loaded(seeded):
    """acme: rules cold -> rules warm -> claude hot; beta: rules cold throughout."""
    with session_scope(seeded) as s:
        acme = AccountRepo(s).get_by_domain("acme.example")
        beta = AccountRepo(s).get_by_domain("beta.example")
        assert acme and beta
        acme.job_count, acme.has_trust_page, acme.has_security_txt = 40, False, False
        s.add_all(
            [
                _score(acme.id, 10, "cold", "rules", D1),
                _score(acme.id, 55, "warm", "rules", D2),
                _score(acme.id, 85, "hot", "claude_code", D3),
                _score(beta.id, 5, "cold", "rules", D1),
                _score(beta.id, 5, "cold", "rules", D3),
                Signal(
                    account_id=acme.id,
                    type="framework_mention",
                    framework="SOC 2",
                    evidence_url="https://x/1",
                    snippet="CONTACT jane@x.com for SOC 2",
                    content_hash="a" * 64,
                ),
                Signal(
                    account_id=acme.id,
                    type="framework_mention",
                    framework="GDPR",
                    evidence_url="https://x/2",
                    snippet="gdpr",
                    content_hash="b" * 64,
                ),
                Signal(
                    account_id=acme.id,
                    type="security_hiring",
                    evidence_url="https://x/1",
                    snippet="Head of GRC",
                    content_hash="c" * 64,
                ),
                Signal(
                    account_id=beta.id,
                    type="framework_mention",
                    framework="SOC 2",
                    evidence_url="https://x/3",
                    snippet="s",
                    content_hash="d" * 64,
                ),
                AccountSnapshot(
                    account_id=acme.id,
                    taken_at=D1,
                    job_count=10,
                    security_titles=[],
                    framework_counts={"SOC 2": 1},
                    enterprise_mentions=0,
                ),
                AccountSnapshot(
                    account_id=acme.id,
                    taken_at=D3,
                    job_count=40,
                    security_titles=["Head of GRC"],
                    framework_counts={"SOC 2": 2},
                    enterprise_mentions=1,
                ),
                Run(
                    kind="pipeline",
                    status="success",
                    started_at=D1,
                    finished_at=D1 + timedelta(seconds=90),
                    counts={"collected": 8, "failed": 2, "new_signals": 5, "http_throttled_429": 3},
                    errors=["e"],
                ),
                Run(
                    kind="pipeline",
                    status="failed",
                    started_at=D2,
                    finished_at=D2 + timedelta(seconds=10),
                    counts={},
                    errors=["boom", "bang"],
                ),
                Contact(account_id=acme.id, role="Head of Security / CISO", persona="champion"),
                InboundLead(
                    payload={"message": "mail me at bob@corp.com"},
                    account_id=acme.id,
                    score=77,
                    routed_to="ae-dach",
                    created_at=D2,
                ),
            ]
        )
    with session_scope(seeded) as s:
        q = JobQueue(s)
        q.enqueue("pipeline")
    return seeded


def q(path, sql):
    return run_select(path, sql, 1000)[1]


def test_refresh_copies_every_table_and_records_meta(loaded, tmp_path):
    path = tmp_path / "w" / "cse.duckdb"
    with session_scope(loaded) as s:
        out = refresh_warehouse(s, path)
    assert out["rows"] == {
        "dim_account": 2,
        "dim_contact_role": 1,
        "fact_score": 5,
        "fact_signal": 4,
        "fact_snapshot": 2,
        "fact_run": 2,
        "fact_job": 1,
        "fact_inbound_lead": 1,
        "fact_feedback": 0,
    }
    meta = dict(q(path, "SELECT key, value FROM meta"))
    assert json.loads(meta["row_counts"]) == out["rows"] and meta["schema_version"] == "1"
    assert q(path, "SELECT count(*) FROM fact_run WHERE duration_s = 90")[0][0] == 1
    assert not Path(str(path) + ".tmp").exists()


def test_refresh_is_idempotent_and_replaces_previous_contents(loaded, tmp_path):
    path = tmp_path / "cse.duckdb"
    with session_scope(loaded) as s:
        first = refresh_warehouse(s, path)
        second = refresh_warehouse(s, path)
    assert first["rows"] == second["rows"]
    with session_scope(loaded) as s:
        acme = AccountRepo(s).get_by_domain("acme.example")
        assert acme is not None
        s.add(_score(acme.id, 90, "hot", "claude_code", D3 + timedelta(hours=1)))
    with session_scope(loaded) as s:
        third = refresh_warehouse(s, path)
    assert third["rows"]["fact_score"] == 6  # a rebuild, not an append
    assert q(path, "SELECT count(*) FROM fact_score")[0][0] == 6


def test_no_free_text_or_personal_data_reaches_the_warehouse(loaded, tmp_path):
    path = tmp_path / "cse.duckdb"
    with session_scope(loaded) as s:
        refresh_warehouse(s, path)
    cols = {
        c
        for (c,) in q(
            path, "SELECT column_name FROM information_schema.columns WHERE table_schema = 'main'"
        )
    }
    assert not cols & {
        "snippet",
        "payload",
        "reasons",
        "next_action",
        "message",
        "email",
        "name_of_person",
    }
    tables = [
        t
        for (t,) in q(
            path, "SELECT table_name FROM information_schema.tables WHERE table_type = 'BASE TABLE'"
        )
    ]
    for t in tables:
        for row in q(path, f"SELECT * FROM {t}"):
            assert not any(isinstance(v, str) and ("@" in v) for v in row), (t, row)
    assert q(path, "SELECT n_reasons FROM fact_score LIMIT 1")[0][0] == 2  # only the count survives


def test_latest_score_and_account_current_view(loaded, tmp_path):
    path = tmp_path / "cse.duckdb"
    with session_scope(loaded) as s:
        refresh_warehouse(s, path)
    rows = {
        r[0]: r
        for r in q(
            path,
            "SELECT domain, tier, score, scorer, framework_posts, security_roles FROM v_account_current",
        )
    }
    assert rows["acme.example"][1:] == ("hot", 85, "claude_code", 2, 1)
    assert rows["beta.example"][1:] == ("cold", 5, "rules", 1, 0)


def test_tier_daily_carries_the_latest_tier_forward(loaded, tmp_path):
    path = tmp_path / "cse.duckdb"
    with session_scope(loaded) as s:
        refresh_warehouse(s, path)
    got = {(str(d), t): n for d, t, n in q(path, "SELECT day, tier, accounts FROM v_tier_daily")}
    # D2: acme re-scored warm; beta (scored D1) is carried forward as cold
    assert got[(str(D1.date()), "cold")] == 2
    assert got[(str(D2.date()), "warm")] == 1 and got[(str(D2.date()), "cold")] == 1
    assert got[(str(D3.date()), "hot")] == 1 and got[(str(D3.date()), "cold")] == 1
    assert (str(D3.date()), "warm") not in got


def test_tier_changes_separate_real_movement_from_scorer_switches(loaded, tmp_path):
    path = tmp_path / "cse.duckdb"
    with session_scope(loaded) as s:
        refresh_warehouse(s, path)
    flips = q(path, "SELECT prev_tier, tier, same_scorer FROM v_tier_changes ORDER BY created_at")
    assert flips == [("cold", "warm", True), ("warm", "hot", False)]
    assert [r[0:2] for r in run_named(path, "tier_changes")[1]] == [
        ("acme.example", D2.replace(tzinfo=None))
    ]
    assert len(run_named(path, "scorer_switches")[1]) == 1


def test_framework_pipeline_scorer_lead_and_snapshot_views(loaded, tmp_path):
    path = tmp_path / "cse.duckdb"
    with session_scope(loaded) as s:
        refresh_warehouse(s, path)
    fw = {
        f: (a, p)
        for f, a, p in q(
            path,
            "SELECT framework, sum(accounts), sum(posts) FROM v_framework_demand GROUP BY framework",
        )
    }
    assert fw == {"SOC 2": (2, 2), "GDPR": (1, 1)}
    health = {
        (str(d), st): (runs, c, f, n, t)
        for d, st, runs, _, c, f, n, t in q(path, "SELECT * FROM v_pipeline_health")
    }
    assert health[(str(D1.date()), "success")] == (1, 8, 2, 5, 3)
    assert health[(str(D2.date()), "failed")] == (
        1,
        0,
        0,
        0,
        0,
    )  # empty counts JSON -> zeros, not NULL
    mix = {s: (n, h) for s, n, _, h in q(path, "SELECT * FROM v_scorer_mix")}
    assert mix["rules"] == (4, 0.0) and mix["claude_code"] == (1, 100.0)
    assert q(path, "SELECT routed_to, leads, avg_score FROM v_lead_funnel") == [
        ("ae-dach", 1, 77.0)
    ]
    assert q(
        path, "SELECT domain, first_jobs, last_jobs, net_change, snapshots FROM v_snapshot_movers"
    ) == [("acme.example", 10, 40, 30, 2)]


@pytest.mark.parametrize("name", sorted(NAMED))
def test_every_named_query_runs_on_populated_and_empty_warehouses(name, loaded, tmp_path):
    from cse.db import make_engine, make_session_factory, upgrade_schema

    full = tmp_path / "full.duckdb"
    with session_scope(loaded) as s:
        refresh_warehouse(s, full)
    cols, rows = run_named(full, name)
    assert cols and isinstance(rows, list)
    url = f"sqlite:///{tmp_path / 'blank.db'}"  # a genuinely empty operational database
    upgrade_schema(url)
    blank = make_session_factory(make_engine(url))
    empty = tmp_path / "empty.duckdb"
    with session_scope(blank) as s:
        refresh_warehouse(s, empty)
    assert run_named(empty, name)[1] == []


def test_security_gap_and_top_hot_use_the_current_tier(loaded, tmp_path):
    path = tmp_path / "cse.duckdb"
    with session_scope(loaded) as s:
        refresh_warehouse(s, path)
    assert [r[0] for r in run_named(path, "security_gap")[1]] == ["acme.example"]
    assert [r[0] for r in run_named(path, "top_hot")[1]] == ["acme.example"]


def test_failed_refresh_leaves_the_previous_warehouse_untouched(loaded, tmp_path, monkeypatch):
    path = tmp_path / "cse.duckdb"
    with session_scope(loaded) as s:
        refresh_warehouse(s, path)
    before = path.read_bytes()
    real = export_mod._insert
    calls = {"n": 0}

    def flaky(con, table, rows):
        calls["n"] += 1
        if calls["n"] == 3:
            raise RuntimeError("disk full")
        return real(con, table, rows)

    monkeypatch.setattr(export_mod, "_insert", flaky)
    with session_scope(loaded) as s, pytest.raises(RuntimeError, match="disk full"):
        refresh_warehouse(s, path)
    assert path.read_bytes() == before
    assert not Path(str(path) + ".tmp").exists() and not Path(str(path) + ".tmp.wal").exists()
    assert q(path, "SELECT count(*) FROM fact_score")[0][0] == 5  # still readable and complete


def test_row_count_mismatch_aborts_before_the_swap(loaded, tmp_path, monkeypatch):
    path = tmp_path / "cse.duckdb"
    real = export_mod._insert
    monkeypatch.setattr(
        export_mod,
        "_insert",
        lambda con, table, rows: real(con, table, rows) + (1 if table == "fact_run" else 0),
    )
    with session_scope(loaded) as s, pytest.raises(WarehouseError, match="fact_run"):
        refresh_warehouse(s, path)
    assert not path.exists()


def test_replace_blocked_by_a_reader_gives_a_clear_error(loaded, tmp_path, monkeypatch):
    path = tmp_path / "cse.duckdb"

    def deny(*a, **k):
        raise PermissionError("locked")

    monkeypatch.setattr(os, "replace", deny)
    with session_scope(loaded) as s, pytest.raises(WarehouseError, match="open in another process"):
        refresh_warehouse(s, path)
    assert not Path(str(path) + ".tmp").exists()


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1; SELECT 2",
        "DROP TABLE dim_account",
        "INSERT INTO meta VALUES ('a','b')",
        "ATTACH 'x.db' AS x",
        "COPY dim_account TO 'out.csv'",
        "SELECT * FROM read_csv('C:/Windows/win.ini')",
        "SELECT * FROM glob('*')",
        "PRAGMA database_list",
        "SET enable_external_access = true",
        "WITH x AS (SELECT 1) DELETE FROM meta",
        "   ",
        "EXPLAIN SELECT 1",
        "CREATE VIEW v AS SELECT 1",
        "SELECT getenv('PATH')",
    ],
)
def test_sql_guard_rejects_anything_that_is_not_a_plain_select(sql):
    with pytest.raises(UnsafeSql):
        assert_read_only(sql)


def test_sql_guard_accepts_selects_and_ignores_comments():
    assert assert_read_only("-- note\nSELECT 1 /* ; drop */;") == "SELECT 1"
    assert assert_read_only("with a as (select 1 as x) select * from a").startswith("with")


def test_engine_level_defences_hold_even_if_the_guard_were_bypassed(loaded, tmp_path):
    path = tmp_path / "cse.duckdb"
    with session_scope(loaded) as s:
        refresh_warehouse(s, path)
    secret = tmp_path / "secret.csv"
    secret.write_text("a\n1\n", encoding="utf-8")
    con = connect_readonly(path)
    try:
        with pytest.raises(duckdb.Error):
            con.execute("INSERT INTO meta VALUES ('x', 'y')")
        with pytest.raises(duckdb.Error):
            con.execute(f"SELECT * FROM read_csv('{secret.as_posix()}')")
    finally:
        con.close()


def test_run_select_limit_missing_file_and_unknown_query(loaded, tmp_path):
    path = tmp_path / "cse.duckdb"
    with session_scope(loaded) as s:
        refresh_warehouse(s, path)
    cols, rows = run_select(path, "SELECT id FROM fact_score ORDER BY id", limit=2)
    assert cols == ["id"] and len(rows) == 2
    with pytest.raises(FileNotFoundError):
        run_select(tmp_path / "nope.duckdb", "SELECT 1")
    with pytest.raises(KeyError, match="unknown query"):
        run_named(path, "nope")


def test_warehouse_agrees_with_the_operational_database(loaded, tmp_path):
    path = tmp_path / "cse.duckdb"
    with session_scope(loaded) as s:
        refresh_warehouse(s, path)
        source = {}
        for sc in AccountRepo(s).latest_scores().values():
            source[sc.tier] = source.get(sc.tier, 0) + 1
    wh = dict(
        q(path, "SELECT tier, count(*) FROM v_account_current WHERE tier IS NOT NULL GROUP BY tier")
    )
    assert wh == source


def test_handler_cli_schedule_and_pipeline_hook(settings, loaded, monkeypatch, tmp_path):
    path = tmp_path / "h.duckdb"
    handler = warehouse_handler(loaded, str(path))
    out = handler({})
    assert out["rows"] > 0 and path.exists()
    with pytest.raises(PermanentError):
        handler({"surprise": 1})
    assert "warehouse_refresh" in build_handlers(settings, loaded)

    monkeypatch.setenv("CSE_DATABASE_URL", settings.database_url)
    monkeypatch.setenv("CSE_WAREHOUSE_PATH", str(tmp_path / "c.duckdb"))
    get_settings.cache_clear()
    r = CliRunner()
    assert (
        r.invoke(cli_app, ["warehouse", "query", "tier_distribution"]).exit_code == 2
    )  # no file yet
    ref = r.invoke(cli_app, ["warehouse", "refresh"])
    assert ref.exit_code == 0 and '"fact_score": 5' in ref.output
    table = r.invoke(cli_app, ["warehouse", "query", "tier_distribution"])
    assert table.exit_code == 0 and "tier" in table.output and "hot" in table.output
    js = r.invoke(cli_app, ["warehouse", "query", "top_hot", "--format", "json"])
    assert json.loads(js.output)[0]["domain"] == "acme.example"
    csv_out = r.invoke(cli_app, ["warehouse", "query", "signals_by_type", "--format", "csv"])
    assert csv_out.output.splitlines()[0] == "type,signals,accounts"
    assert (
        "framework_mention" in r.invoke(cli_app, ["warehouse", "queries"]).output + csv_out.output
    )
    assert (
        r.invoke(
            cli_app,
            ["warehouse", "sql", "SELECT count(*) AS n FROM fact_score", "--format", "json"],
        )
        .output.strip()
        .startswith("[")
    )
    assert r.invoke(cli_app, ["warehouse", "sql", "DROP TABLE meta"]).exit_code == 2
    assert r.invoke(cli_app, ["warehouse", "sql", "SELECT * FROM nope_table"]).exit_code == 1
    assert r.invoke(cli_app, ["warehouse", "query", "nope"]).exit_code == 2
    sched = r.invoke(
        cli_app, ["schedule", "wh", "--kind", "warehouse_refresh", "--every-minutes", "60"]
    )
    assert sched.exit_code == 0 and "wh" in sched.output
    assert r.invoke(cli_app, ["schedule", "x", "--kind", "bogus"]).exit_code != 0
    get_settings.cache_clear()


def test_successful_pipeline_job_queues_one_deduplicated_warehouse_refresh(seeded, settings):
    import cse.jobs.handlers as h

    orig = h.execute_run
    h.execute_run = lambda *a, **k: {"status": "success", "errors": [], "counts": {}}  # type: ignore[assignment]
    try:
        handler = h.pipeline_handler(seeded, lambda use_llm: object())  # type: ignore[arg-type,return-value]
        handler({"seed": False})
        handler({"seed": False})
    finally:
        h.execute_run = orig
    with session_scope(seeded) as s:
        stats = JobQueue(s).stats()
    assert stats["queued"] == 1  # two runs, one refresh job


# --- reviewer-driven hardening ------------------------------------------------------------------
def test_each_refresh_builds_in_its_own_private_temp_file(loaded, tmp_path, monkeypatch):
    path = tmp_path / "cse.duckdb"
    seen: list[str] = []
    real = export_mod.duckdb.connect

    def spy(p, *a, **k):
        seen.append(Path(p).name)
        return real(p, *a, **k)

    monkeypatch.setattr(export_mod.duckdb, "connect", spy)
    with session_scope(loaded) as s:
        refresh_warehouse(s, path)
        refresh_warehouse(s, path)
    assert len(seen) == 2 and seen[0] != seen[1] and all(n.endswith(".tmp") for n in seen)
    assert not list(tmp_path.glob("*.tmp*"))


def test_two_overlapping_refreshes_do_not_corrupt_each_other(loaded, tmp_path):
    import threading

    path = tmp_path / "cse.duckdb"
    errors: list[BaseException] = []

    def go():
        try:
            with session_scope(loaded) as s:
                refresh_warehouse(s, path)
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=go) for _ in range(2)]
    [t.start() for t in threads]
    [t.join(timeout=60) for t in threads]
    # on Windows the loser may be refused the final swap with a clear WarehouseError; never a corrupt file
    assert all(isinstance(e, WarehouseError) for e in errors), errors
    assert q(path, "SELECT count(*) FROM fact_score")[0][0] == 5
    assert not list(tmp_path.glob("*.tmp*"))


def test_validation_compares_against_the_source_not_just_the_inserted_rows(
    loaded, tmp_path, monkeypatch
):
    path = tmp_path / "cse.duckdb"
    real = export_mod._insert

    def drop_one_but_report_all(con, table, rows):
        rows = list(rows)
        if table == "fact_score":
            n = real(con, table, rows[:-1])
            return n + 1  # lies: claims it wrote every row
        return real(con, table, rows)

    monkeypatch.setattr(export_mod, "_insert", drop_one_but_report_all)
    with session_scope(loaded) as s, pytest.raises(WarehouseError, match="fact_score"):
        refresh_warehouse(s, path)
    assert not path.exists()


def test_stale_temp_builds_are_cleaned_but_fresh_ones_are_left_alone(loaded, tmp_path):
    path = tmp_path / "cse.duckdb"
    old = tmp_path / "cse.duckdb.111.deadbeef.tmp"
    fresh = tmp_path / "cse.duckdb.222.cafebabe.tmp"
    old.write_bytes(b"x")
    fresh.write_bytes(b"x")
    ancient = datetime.now().timestamp() - 7200
    os.utime(old, (ancient, ancient))
    with session_scope(loaded) as s:
        refresh_warehouse(s, path)
    assert not old.exists() and fresh.exists()


def test_evidence_urls_lose_query_strings_and_fragments(seeded, tmp_path):
    with session_scope(seeded) as s:
        acme = AccountRepo(s).get_by_domain("acme.example")
        assert acme is not None
        s.add(
            Signal(
                account_id=acme.id,
                type="framework_mention",
                framework="SOC 2",
                evidence_url="https://jobs.example/p/1?gh_jid=9&ref=jane.doe#apply",
                snippet="s",
                content_hash="e" * 64,
            )
        )
    path = tmp_path / "cse.duckdb"
    with session_scope(seeded) as s:
        refresh_warehouse(s, path)
    assert q(path, "SELECT evidence_url FROM fact_signal") == [("https://jobs.example/p/1",)]


def test_pipeline_health_survives_odd_counts_json(seeded, tmp_path):
    with session_scope(seeded) as s:
        s.add_all(
            [
                Run(
                    kind="pipeline",
                    status="success",
                    started_at=D1,
                    finished_at=D1,
                    counts={
                        "collected": 3.5,
                        "failed": ["x"],
                        "new_signals": "n/a",
                        "http_throttled_429": None,
                    },
                ),
                Run(
                    kind="pipeline",
                    status="success",
                    started_at=D1,
                    finished_at=D1,
                    counts={"collected": 7},
                ),
            ]
        )
    path = tmp_path / "cse.duckdb"
    with session_scope(seeded) as s:
        refresh_warehouse(s, path)
    rows = q(
        path, "SELECT runs, collected, failed, new_signals, throttled_429 FROM v_pipeline_health"
    )
    # lists, strings and nulls count as 0 instead of failing the view; a float is rounded (3.5 -> 4)
    assert rows == [(2, 11, 0, 0, 0)]


def test_same_scorer_is_null_safe(seeded, tmp_path):
    with session_scope(seeded) as s:
        acme = AccountRepo(s).get_by_domain("acme.example")
        assert acme is not None
        s.add_all(
            [_score(acme.id, 10, "cold", "rules", D1), _score(acme.id, 60, "warm", "rules", D2)]
        )
    path = tmp_path / "cse.duckdb"
    with session_scope(seeded) as s:
        refresh_warehouse(s, path)
    assert q(path, "SELECT same_scorer FROM v_tier_changes") == [(True,)]


def test_runaway_queries_are_cancelled(loaded, tmp_path):
    from cse.warehouse.queries import QueryTimeout

    path = tmp_path / "cse.duckdb"
    with session_scope(loaded) as s:
        refresh_warehouse(s, path)
    with pytest.raises(QueryTimeout):
        run_select(path, "SELECT x FROM range(100000000000) t(x) ORDER BY random()", timeout_s=0.5)


def test_common_functions_are_no_longer_false_positives():
    assert assert_read_only("SELECT replace(domain, 'www.', '') FROM dim_account")
    assert assert_read_only("SELECT * FROM dim_account WHERE name = 'Dataset Inc'")
