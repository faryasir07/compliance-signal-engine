"""Named analytics queries and a guarded read-only SQL runner."""

from __future__ import annotations

import re
import threading
from pathlib import Path
from typing import Any

import duckdb

NAMED: dict[str, tuple[str, str]] = {
    "tier_distribution": (
        "Accounts by current tier",
        "SELECT tier, count(*) AS accounts, round(avg(score), 1) AS avg_score "
        "FROM v_account_current WHERE tier IS NOT NULL GROUP BY tier ORDER BY avg_score DESC",
    ),
    "top_hot": (
        "Hot accounts with the evidence behind them",
        "SELECT domain, country, industry, score, score_frameworks, security_roles, framework_posts "
        "FROM v_account_current WHERE tier = 'hot' ORDER BY score DESC, domain",
    ),
    "tier_trend": (
        "Daily tier counts (latest score carried forward)",
        "SELECT * FROM v_tier_daily",
    ),
    "tier_changes": (
        "Tier flips where the same scorer produced both scores (real movement)",
        "SELECT domain, created_at, prev_tier, tier, prev_score, score, scorer "
        "FROM v_tier_changes WHERE same_scorer ORDER BY created_at DESC",
    ),
    "scorer_switches": (
        "Tier flips caused only by a different scorer (rules vs LLM disagreement)",
        "SELECT domain, created_at, prev_tier, tier, prev_score, score, scorer "
        "FROM v_tier_changes WHERE NOT same_scorer ORDER BY created_at DESC",
    ),
    "framework_demand": (
        "Accounts and posts per framework",
        "SELECT framework, sum(accounts) AS accounts, sum(posts) AS posts "
        "FROM v_framework_demand GROUP BY framework ORDER BY accounts DESC",
    ),
    "country_heat": (
        "Hot/warm share per country",
        "SELECT country, count(*) AS accounts, count(*) FILTER (WHERE tier = 'hot') AS hot, "
        "count(*) FILTER (WHERE tier = 'warm') AS warm FROM v_account_current "
        "GROUP BY country ORDER BY hot DESC, warm DESC, country",
    ),
    "industry_mix": (
        "Tier mix per industry",
        "SELECT industry, count(*) AS accounts, count(*) FILTER (WHERE tier = 'hot') AS hot, "
        "count(*) FILTER (WHERE tier = 'warm') AS warm, count(*) FILTER (WHERE tier = 'cold') AS cold "
        "FROM v_account_current GROUP BY industry ORDER BY hot DESC, accounts DESC",
    ),
    "security_gap": (
        "Hot/warm accounts with neither a trust page nor security.txt (easy conversation opener)",
        "SELECT domain, tier, score, security_roles FROM v_account_current "
        "WHERE tier IN ('hot', 'warm') AND has_trust_page IS FALSE AND has_security_txt IS FALSE "
        "ORDER BY score DESC",
    ),
    "pipeline_health": (
        "Runs per day with error and throttling totals",
        "SELECT * FROM v_pipeline_health",
    ),
    "scorer_mix": ("Scores by provider", "SELECT * FROM v_scorer_mix"),
    "lead_funnel": ("Inbound leads by day and routing", "SELECT * FROM v_lead_funnel"),
    "snapshot_movers": (
        "Accounts whose open roles changed between first and last snapshot",
        "SELECT * FROM v_snapshot_movers WHERE net_change <> 0 ORDER BY abs(net_change) DESC",
    ),
    "feedback_agreement": (
        "Human verdicts vs the tier each scorer showed (agreement, false hot, missed hot)",
        "SELECT * FROM v_feedback_agreement",
    ),
    "signals_by_type": (
        "Signal counts by type",
        "SELECT type, count(*) AS signals, count(DISTINCT account_id) AS accounts "
        "FROM fact_signal GROUP BY type ORDER BY signals DESC",
    ),
}

_COMMENTS = re.compile(r"--[^\n]*|/\*.*?\*/", re.S)
_FORBIDDEN = re.compile(
    r"\b(attach|detach|copy|install|load|pragma|export|import|create|drop|insert|update|delete|"
    r"alter|call|reset|checkpoint|vacuum|truncate|begin|commit|rollback)\b|"
    r"\b(read_\w+|write_\w+|glob|parquet_\w+|sniff_csv|getenv|current_setting)\s*\(",
    re.I,
)


class UnsafeSql(ValueError):
    pass


def assert_read_only(sql: str) -> str:
    """Accept a single SELECT/WITH statement; reject everything else. Returns the cleaned SQL."""
    cleaned = _COMMENTS.sub(" ", sql).strip().rstrip(";").strip()
    if not cleaned:
        raise UnsafeSql("empty statement")
    if ";" in cleaned:
        raise UnsafeSql("only one statement is allowed")
    if cleaned.split(None, 1)[0].lower() not in ("select", "with"):
        raise UnsafeSql("only SELECT or WITH queries are allowed")
    bad = _FORBIDDEN.search(cleaned)
    if bad:
        raise UnsafeSql(f"not allowed in a read-only query: {bad.group(0).strip()}")
    return cleaned


def connect_readonly(path: str | Path) -> duckdb.DuckDBPyConnection:
    if not Path(path).exists():
        raise FileNotFoundError(f"warehouse not found: {path} (run `cse warehouse refresh`)")
    # second line of defence behind assert_read_only: the file is read-only and the engine may
    # not touch the file system or network
    # resource limits keep a runaway ad-hoc query from starving the host
    config: dict[str, str | bool | int | float | list[str]] = {
        "enable_external_access": False,
        "memory_limit": "1GB",
        "threads": 2,
    }
    return duckdb.connect(str(path), read_only=True, config=config)


class QueryTimeout(TimeoutError):
    pass


def run_select(
    path: str | Path, sql: str, limit: int = 200, timeout_s: float = 15.0
) -> tuple[list[str], list[tuple[Any, ...]]]:
    cleaned = assert_read_only(sql)
    con = connect_readonly(path)
    timer = threading.Timer(timeout_s, con.interrupt)
    timer.start()
    try:
        # `cleaned` passed assert_read_only and the file is opened read-only without file access
        cur = con.execute(f"SELECT * FROM ({cleaned}) AS q LIMIT {int(limit)}")  # nosec B608
        cols = [d[0] for d in cur.description or []]
        return cols, cur.fetchall()
    except duckdb.InterruptException as e:
        raise QueryTimeout(f"query exceeded {timeout_s:g}s and was cancelled") from e
    finally:
        timer.cancel()
        con.close()


def run_named(path: str | Path, name: str, limit: int = 200):
    if name not in NAMED:
        raise KeyError(f"unknown query {name!r}; choose one of: {', '.join(sorted(NAMED))}")
    return run_select(path, NAMED[name][1], limit)
