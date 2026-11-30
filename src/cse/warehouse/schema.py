"""Warehouse DDL and analytical views (DuckDB).

Privacy by design: the warehouse holds roles, counts and timestamps only. Free text (signal
snippets, lead payloads, reasons, next actions) is NOT exported.
"""

from __future__ import annotations

TABLES: dict[str, str] = {
    "dim_account": """
        CREATE TABLE dim_account (
            id INTEGER PRIMARY KEY, domain VARCHAR, name VARCHAR, country VARCHAR, industry VARCHAR,
            ats VARCHAR, job_count INTEGER, has_security_txt BOOLEAN, has_trust_page BOOLEAN,
            last_collected_at TIMESTAMP, created_at TIMESTAMP)""",
    "dim_contact_role": """
        CREATE TABLE dim_contact_role (account_id INTEGER, role VARCHAR, persona VARCHAR)""",
    "fact_score": """
        CREATE TABLE fact_score (
            id INTEGER PRIMARY KEY, account_id INTEGER, score INTEGER, tier VARCHAR, scorer VARCHAR,
            frameworks VARCHAR, n_reasons INTEGER, created_at TIMESTAMP)""",
    "fact_signal": """
        CREATE TABLE fact_signal (
            id INTEGER PRIMARY KEY, account_id INTEGER, type VARCHAR, framework VARCHAR,
            evidence_url VARCHAR, detected_at TIMESTAMP)""",
    "fact_snapshot": """
        CREATE TABLE fact_snapshot (
            id INTEGER PRIMARY KEY, account_id INTEGER, taken_at TIMESTAMP, job_count INTEGER,
            n_security_titles INTEGER, framework_counts JSON, enterprise_mentions INTEGER,
            has_security_txt BOOLEAN, has_trust_page BOOLEAN)""",
    "fact_run": """
        CREATE TABLE fact_run (
            id INTEGER PRIMARY KEY, kind VARCHAR, started_at TIMESTAMP, finished_at TIMESTAMP,
            status VARCHAR, duration_s DOUBLE, counts JSON, n_errors INTEGER)""",
    "fact_job": """
        CREATE TABLE fact_job (
            id INTEGER PRIMARY KEY, kind VARCHAR, status VARCHAR, attempts INTEGER,
            created_at TIMESTAMP, finished_at TIMESTAMP)""",
    "fact_inbound_lead": """
        CREATE TABLE fact_inbound_lead (
            id INTEGER PRIMARY KEY, account_id INTEGER, score INTEGER, routed_to VARCHAR,
            created_at TIMESTAMP)""",
    "fact_feedback": """
        CREATE TABLE fact_feedback (
            id INTEGER PRIMARY KEY, account_id INTEGER, label VARCHAR, tier_at_time VARCHAR,
            scorer VARCHAR, source VARCHAR, created_at TIMESTAMP)""",
    "meta": "CREATE TABLE meta (key VARCHAR PRIMARY KEY, value VARCHAR)",
}

VIEWS: dict[str, str] = {
    "v_latest_score": """
        SELECT * EXCLUDE (rn) FROM (
            SELECT s.*, row_number() OVER (PARTITION BY account_id ORDER BY id DESC) AS rn
            FROM fact_score s) WHERE rn = 1""",
    "v_account_current": """
        SELECT a.*, l.score, l.tier, l.scorer, l.frameworks AS score_frameworks,
               coalesce(g.framework_posts, 0) AS framework_posts,
               coalesce(g.security_roles, 0) AS security_roles,
               coalesce(g.enterprise_posts, 0) AS enterprise_posts
        FROM dim_account a
        LEFT JOIN v_latest_score l ON l.account_id = a.id
        LEFT JOIN (
            SELECT account_id,
                   count(*) FILTER (WHERE type = 'framework_mention') AS framework_posts,
                   count(*) FILTER (WHERE type = 'security_hiring') AS security_roles,
                   count(*) FILTER (WHERE type = 'enterprise_language') AS enterprise_posts
            FROM fact_signal GROUP BY account_id) g ON g.account_id = a.id""",
    # latest tier per account carried forward to every day on which anything was scored
    "v_tier_daily": """
        WITH days AS (SELECT DISTINCT CAST(created_at AS DATE) AS day FROM fact_score),
        daily AS (
            SELECT account_id, CAST(created_at AS DATE) AS day, arg_max(tier, id) AS tier
            FROM fact_score GROUP BY 1, 2),
        grid AS (SELECT a.id AS account_id, d.day FROM dim_account a CROSS JOIN days d),
        filled AS (
            SELECT g.day, g.account_id,
                   last_value(dl.tier IGNORE NULLS) OVER (
                       PARTITION BY g.account_id ORDER BY g.day) AS tier
            FROM grid g LEFT JOIN daily dl ON dl.account_id = g.account_id AND dl.day = g.day)
        SELECT day, tier, count(*) AS accounts FROM filled WHERE tier IS NOT NULL
        GROUP BY day, tier ORDER BY day, tier""",
    # tier flips; `same_scorer` separates real movement from a rules<->LLM scorer switch
    "v_tier_changes": """
        SELECT account_id, domain, created_at, prev_tier, tier, prev_score, score, scorer,
               prev_scorer IS NOT DISTINCT FROM scorer AS same_scorer
        FROM (
            SELECT s.account_id, a.domain, s.created_at, s.tier, s.score, s.scorer,
                   lag(s.tier) OVER w AS prev_tier, lag(s.score) OVER w AS prev_score,
                   lag(s.scorer) OVER w AS prev_scorer
            FROM fact_score s JOIN dim_account a ON a.id = s.account_id
            WINDOW w AS (PARTITION BY s.account_id ORDER BY s.id))
        WHERE prev_tier IS NOT NULL AND prev_tier <> tier""",
    "v_framework_demand": """
        SELECT s.framework, a.country, a.industry,
               count(DISTINCT s.account_id) AS accounts, count(*) AS posts
        FROM fact_signal s JOIN dim_account a ON a.id = s.account_id
        WHERE s.type = 'framework_mention' AND s.framework IS NOT NULL
        GROUP BY ALL""",
    "v_pipeline_health": """
        SELECT CAST(started_at AS DATE) AS day, status, count(*) AS runs,
               round(avg(duration_s), 1) AS avg_seconds,
               sum(coalesce(TRY_CAST(json_extract_string(counts, '$.collected') AS INTEGER), 0)) AS collected,
               sum(coalesce(TRY_CAST(json_extract_string(counts, '$.failed') AS INTEGER), 0)) AS failed,
               sum(coalesce(TRY_CAST(json_extract_string(counts, '$.new_signals') AS INTEGER), 0)) AS new_signals,
               sum(coalesce(TRY_CAST(json_extract_string(counts, '$.http_throttled_429') AS INTEGER), 0)) AS throttled_429
        FROM fact_run GROUP BY ALL ORDER BY day, status""",
    "v_scorer_mix": """
        SELECT scorer, count(*) AS scores, round(avg(score), 1) AS avg_score,
               round(100.0 * count(*) FILTER (WHERE tier = 'hot') / count(*), 1) AS pct_hot
        FROM fact_score GROUP BY scorer ORDER BY scores DESC""",
    "v_lead_funnel": """
        SELECT CAST(created_at AS DATE) AS day, routed_to, count(*) AS leads,
               round(avg(score), 1) AS avg_score
        FROM fact_inbound_lead GROUP BY ALL ORDER BY day, routed_to""",
    # human verdicts vs what each scorer showed: the only measure of real-world accuracy we have
    "v_feedback_agreement": """
        SELECT coalesce(scorer, 'unknown') AS scorer, count(*) AS verdicts,
               count(*) FILTER (WHERE label = tier_at_time) AS agree,
               round(100.0 * count(*) FILTER (WHERE label = tier_at_time) / count(*), 1) AS pct_agree,
               count(*) FILTER (WHERE tier_at_time = 'hot' AND label <> 'hot') AS false_hot,
               count(*) FILTER (WHERE tier_at_time <> 'hot' AND label = 'hot') AS missed_hot
        FROM (
            SELECT *, row_number() OVER (PARTITION BY account_id ORDER BY id DESC) AS rn
            FROM fact_feedback WHERE tier_at_time IS NOT NULL) WHERE rn = 1
        GROUP BY ALL ORDER BY verdicts DESC""",
    "v_snapshot_movers": """
        SELECT a.domain, f.first_jobs, f.last_jobs, f.last_jobs - f.first_jobs AS net_change,
               f.snapshots, f.first_at, f.last_at
        FROM (
            SELECT account_id, count(*) AS snapshots,
                   arg_min(job_count, taken_at) AS first_jobs, arg_max(job_count, taken_at) AS last_jobs,
                   min(taken_at) AS first_at, max(taken_at) AS last_at
            FROM fact_snapshot GROUP BY account_id HAVING count(*) >= 2) f
        JOIN dim_account a ON a.id = f.account_id""",
}
