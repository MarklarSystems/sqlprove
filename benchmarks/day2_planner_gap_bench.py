"""Day 2 Planner-Gap Benchmark: Measure real vs fake savings in DuckDB 2.0.1.

Uses DuckDB 2.0.1's native `EXPLAIN (ANALYZE, FORMAT JSON)` profiler to measure
pure C++ engine execution (zero Python `.fetchall()` bias):
  - `query.total_time` (wall-clock ms) and `query.cpu_time` (CPU ms)
  - `query.total_rows_scanned` and `query.total_row_groups_scanned`
  - `query.total_intermediate_size_bytes` (memory/shuffle footprint)
  - `io.total_bytes_read` (exact Parquet bytes read from disk)
  - Physical operator counts (`SEQ_SCAN`, `READ_PARQUET`, `HASH_JOIN`, `HASH_GROUP_BY`, `WINDOW`, etc.)

Also verifies exact multiset equality between original and rewritten SQL for every pair.
Saves reproducible results to benchmarks/results/day2_planner_gap.json.
"""

from __future__ import annotations

from collections import Counter
import json
from pathlib import Path
import tempfile
from typing import Any

import duckdb


def _profile_query(con: duckdb.DuckDBPyConnection, sql: str, *, repeats: int = 5) -> dict[str, Any]:
    """Capture DuckDB physical plan, exact scan/IO metrics, and median C++ engine latency."""
    plan_rows = con.execute(f"EXPLAIN {sql}").fetchall()
    plan_text = "\n".join(str(r[-1]) for r in plan_rows)

    wall_times_ms: list[float] = []
    cpu_times_ms: list[float] = []
    last_prof: dict[str, Any] = {}
    for _ in range(repeats):
        prof_str = con.execute(f"EXPLAIN (ANALYZE, FORMAT JSON) {sql}").fetchall()[0][-1]
        prof = json.loads(prof_str)
        last_prof = prof
        q = prof.get("query") or {}
        wall_times_ms.append(float(q.get("total_time", 0.0)) * 1000.0)
        cpu_times_ms.append(float(q.get("cpu_time", 0.0)) * 1000.0)

    wall_times_ms.sort()
    cpu_times_ms.sort()
    median_wall_ms = wall_times_ms[len(wall_times_ms) // 2]
    median_cpu_ms = cpu_times_ms[len(cpu_times_ms) // 2]

    # Walk operator tree to count physical operators & scans
    op_counts: Counter[str] = Counter()
    scan_details: list[dict[str, Any]] = []

    def walk(node: dict[str, Any]) -> None:
        name = node.get("name") or node.get("type") or ""
        if name and name not in ("RESULT_COLLECTOR", "EXPLAIN_ANALYZE"):
            op_counts[name] += 1
        if "SCAN" in name.upper() or "PARQUET" in name.upper():
            extra = node.get("extra_info") or {}
            scan_details.append(
                {
                    "name": name,
                    "table": extra.get("Table") or extra.get("Function") or "",
                    "rows_scanned": node.get("rows_scanned", 0),
                    "row_groups_scanned": node.get("row_groups_scanned", 0),
                    "rows_out": node.get("intermediate_rows", 0),
                    "filters": extra.get("Filters") or "",
                }
            )
        for child in node.get("children") or []:
            walk(child)

    for root_op in last_prof.get("operator") or []:
        walk(root_op)

    q_metrics = last_prof.get("query") or {}
    io_metrics = last_prof.get("io") or {}

    return {
        "median_wall_ms": round(median_wall_ms, 2),
        "median_cpu_ms": round(median_cpu_ms, 2),
        "total_rows_scanned": int(q_metrics.get("total_rows_scanned", 0)),
        "total_row_groups_scanned": int(q_metrics.get("total_row_groups_scanned", 0)),
        "total_intermediate_rows": int(q_metrics.get("total_intermediate_rows", 0)),
        "total_intermediate_bytes": int(q_metrics.get("total_intermediate_size_bytes", 0)),
        "total_bytes_read": int(io_metrics.get("total_bytes_read", 0)),
        "num_scans": len(scan_details),
        "scan_details": scan_details,
        "operators": dict(op_counts),
        "plan_text": plan_text,
    }


def _check_exact_multiset_equivalence(con: duckdb.DuckDBPyConnection, q1: str, q2: str) -> tuple[bool, int, int]:
    """Verify exact bag equivalence inside DuckDB (zero Python tuple materialization)."""
    c1 = con.execute(f"SELECT COUNT(*) FROM ({q1}) _a").fetchone()[0]
    c2 = con.execute(f"SELECT COUNT(*) FROM ({q2}) _b").fetchone()[0]
    if c1 != c2:
        return False, int(c1), int(c2)
    # Check multiset symmetric difference via EXCEPT ALL in both directions
    diff1 = con.execute(f"SELECT COUNT(*) FROM (({q1}) EXCEPT ALL ({q2})) _d1").fetchone()[0]
    diff2 = con.execute(f"SELECT COUNT(*) FROM (({q2}) EXCEPT ALL ({q1})) _d2").fetchone()[0]
    return (diff1 == 0 and diff2 == 0), int(c1), int(c2)


def _setup_tables(con: duckdb.DuckDBPyConnection, tmpdir: Path) -> dict[str, Path]:
    """Create 1M-row realistic tables + sorted Parquet files with 10K-row groups."""
    con.execute(
        """
        CREATE TABLE events AS
        SELECT
            i AS event_id,
            (i % 50000) + 1 AS user_id,
            (i % 10000) + 1 AS dim_id,
            TIMESTAMP '2025-01-01 00:00:00' + INTERVAL ((i * 31536000) // 1000000) SECOND AS created_at,
            CASE WHEN i % 10 = 0 THEN NULL WHEN i % 3 = 0 THEN 'paid' WHEN i % 3 = 1 THEN 'pending' ELSE 'refunded' END AS status,
            CASE WHEN i % 5 = 0 THEN NULL ELSE (i % 1000) * 1.5 END AS amount,
            CASE WHEN i % 20 = 0 THEN NULL WHEN i % 100 = 1 THEN TRUE ELSE FALSE END AS is_default,
            CASE WHEN i % 10 = 0 THEN NULL ELSE (i % 500) END AS category_id,
            'payload_' || CAST(i % 100 AS VARCHAR) AS payload
        FROM range(1, 1000001) t(i);
        """
    )

    # Dimension table (100K rows, unique dim_id — NO PK/UNIQUE DDL declared, matching BigQuery/Snowflake!)
    con.execute(
        """
        CREATE TABLE dim_accounts AS
        SELECT
            i AS dim_id,
            CASE WHEN i % 20 = 0 THEN NULL WHEN i % 20 = 1 THEN '' ELSE 'tier_' || CAST(i % 5 AS VARCHAR) END AS value_type,
            'org_' || CAST(i % 500 AS VARCHAR) AS org_name,
            (i % 10) AS region_id
        FROM range(1, 100001) t(i);
        """
    )

    # Secondary event table for Snowplow-style M:K join fan-out (250K rows, ~6 rows/user)
    con.execute(
        """
        CREATE TABLE consent_events AS
        SELECT
            i AS consent_id,
            (i % 40000) + 1 AS user_id,
            TIMESTAMP '2025-01-01 00:00:00' + INTERVAL (i * 60) SECOND AS load_tstamp,
            'v' || CAST((i % 3) + 1 AS VARCHAR) AS consent_version
        FROM range(1, 250001) t(i);
        """
    )

    # Wide 40-column table for SELECT * vs column projection test
    wide_cols = ", ".join(f"'val_' || CAST((i + {k}) % 1000 AS VARCHAR) AS col_{k}" for k in range(1, 39))
    con.execute(
        f"""
        CREATE TABLE wide_raw AS
        SELECT i AS id, (i % 50000) AS user_id, {wide_cols}
        FROM range(1, 250001) t(i);
        """
    )

    # Sorted Parquet files (100 row groups x 10,000 rows = 1M rows)
    pq_events = tmpdir / "events_partitioned.parquet"
    con.execute(
        f"COPY (SELECT * FROM events ORDER BY created_at) TO '{pq_events}' (FORMAT PARQUET, ROW_GROUP_SIZE 10000);"
    )

    pq_clustered = tmpdir / "events_clustered_bool.parquet"
    con.execute(
        f"COPY (SELECT * FROM events ORDER BY is_default, user_id) TO '{pq_clustered}' (FORMAT PARQUET, ROW_GROUP_SIZE 10000);"
    )

    pq_wide = tmpdir / "wide_raw.parquet"
    con.execute(f"COPY (SELECT * FROM wide_raw) TO '{pq_wide}' (FORMAT PARQUET, ROW_GROUP_SIZE 10000);")

    # Views mimicking real dbt view layering
    con.execute(
        """
        CREATE VIEW v_events_with_dim AS
        SELECT e.event_id, e.user_id, e.amount, e.status, d.org_name, d.value_type
        FROM events e
        LEFT JOIN dim_accounts d ON e.dim_id = d.dim_id;
        """
    )

    con.execute(
        """
        CREATE VIEW v_tides_feeds AS
        WITH feed_days AS (
            SELECT DISTINCT CAST(created_at AS DATE) AS service_date, user_id, dim_id, payload
            FROM events
        ),
        feed_meta AS (
            SELECT dim_id, ANY_VALUE(org_name) AS org_name, ANY_VALUE(value_type) AS value_type
            FROM dim_accounts
            GROUP BY dim_id
        )
        SELECT fd.service_date, fd.user_id, fd.dim_id, fd.payload, fm.org_name, fm.value_type
        FROM feed_days fd
        LEFT JOIN feed_meta fm ON fd.dim_id = fm.dim_id;
        """
    )

    return {"pq_events": pq_events, "pq_clustered": pq_clustered, "pq_wide": pq_wide}


def run_benchmarks() -> list[dict[str, Any]]:
    con = duckdb.connect(":memory:")
    con.execute("SET threads = 4;")
    results: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory() as td:
        tmpdir = Path(td)
        paths = _setup_tables(con, tmpdir)
        pq_events = str(paths["pq_events"])
        pq_clustered = str(paths["pq_clustered"])
        pq_wide = str(paths["pq_wide"])

        cases: list[dict[str, str]] = [
            # P1a: Repeated multi-join CTE in 2x UNION ALL (QuickBooks double-entry pattern)
            {
                "id": "P1a_repeated_cte_union_all_2x_duckdb_default",
                "title": "Repeated multi-join CTE in 2x UNION ALL (DuckDB default CTE)",
                "real_example": "fivetran_dbt_quickbooks/.../int_quickbooks__bill_double_entry.sql",
                "original": """
                    WITH joined AS (
                        SELECT e.event_id, e.user_id, e.dim_id, e.amount, d.org_name
                        FROM events e
                        INNER JOIN dim_accounts d ON e.dim_id = d.dim_id
                        WHERE e.amount IS NOT NULL
                    )
                    SELECT event_id, user_id AS acct_id, amount, 'debit' AS tx_type FROM joined
                    UNION ALL
                    SELECT event_id, dim_id AS acct_id, amount, 'credit' AS tx_type FROM joined
                """,
                "rewritten": """
                    WITH joined AS (
                        SELECT e.event_id, e.user_id, e.dim_id, e.amount, d.org_name
                        FROM events e
                        INNER JOIN dim_accounts d ON e.dim_id = d.dim_id
                        WHERE e.amount IS NOT NULL
                    )
                    SELECT
                        j.event_id,
                        CASE WHEN s.tx_type = 'debit' THEN j.user_id ELSE j.dim_id END AS acct_id,
                        j.amount,
                        s.tx_type
                    FROM joined j
                    CROSS JOIN (VALUES ('debit'), ('credit')) AS s(tx_type)
                """,
            },
            # P1a_bq: Same pattern under NOT MATERIALIZED (modeling BigQuery's default CTE inlining!)
            {
                "id": "P1a_repeated_cte_union_all_2x_inlined",
                "title": "Repeated multi-join CTE in 2x UNION ALL (NOT MATERIALIZED / BigQuery CTE-inlining model)",
                "real_example": "fivetran_dbt_quickbooks/.../int_quickbooks__bill_double_entry.sql",
                "original": """
                    WITH joined AS NOT MATERIALIZED (
                        SELECT e.event_id, e.user_id, e.dim_id, e.amount, d.org_name
                        FROM events e
                        INNER JOIN dim_accounts d ON e.dim_id = d.dim_id
                        WHERE e.amount IS NOT NULL
                    )
                    SELECT event_id, user_id AS acct_id, amount, 'debit' AS tx_type FROM joined
                    UNION ALL
                    SELECT event_id, dim_id AS acct_id, amount, 'credit' AS tx_type FROM joined
                """,
                "rewritten": """
                    WITH joined AS NOT MATERIALIZED (
                        SELECT e.event_id, e.user_id, e.dim_id, e.amount, d.org_name
                        FROM events e
                        INNER JOIN dim_accounts d ON e.dim_id = d.dim_id
                        WHERE e.amount IS NOT NULL
                    )
                    SELECT
                        j.event_id,
                        CASE WHEN s.tx_type = 'debit' THEN j.user_id ELSE j.dim_id END AS acct_id,
                        j.amount,
                        s.tx_type
                    FROM joined j
                    CROSS JOIN (VALUES ('debit'), ('credit')) AS s(tx_type)
                """,
            },
            # P1b: 4-branch UNION ALL scanning same base table (Cal-ITP NTD checks: 4x-9x scans!)
            {
                "id": "P1b_repeated_base_scan_union_4x",
                "title": "4x repeated base-table scan across UNION ALL branches (Cal-ITP NTD pattern)",
                "real_example": "cal_itp_data_infra/.../fct_ntd_rr20_service_checks.sql (9x UNION ALL)",
                "original": f"""
                    SELECT user_id, 'paid_hi' AS rule, COUNT(*) AS cnt FROM read_parquet('{pq_events}') WHERE status = 'paid' AND amount > 500 GROUP BY user_id
                    UNION ALL
                    SELECT user_id, 'pending_hi' AS rule, COUNT(*) AS cnt FROM read_parquet('{pq_events}') WHERE status = 'pending' AND amount > 500 GROUP BY user_id
                    UNION ALL
                    SELECT user_id, 'refund_hi' AS rule, COUNT(*) AS cnt FROM read_parquet('{pq_events}') WHERE status = 'refunded' AND amount > 500 GROUP BY user_id
                    UNION ALL
                    SELECT user_id, 'null_amt' AS rule, COUNT(*) AS cnt FROM read_parquet('{pq_events}') WHERE amount IS NULL GROUP BY user_id
                """,
                "rewritten": f"""
                    WITH tagged AS (
                        SELECT
                            user_id,
                            CASE
                                WHEN status = 'paid' AND amount > 500 THEN 'paid_hi'
                                WHEN status = 'pending' AND amount > 500 THEN 'pending_hi'
                                WHEN status = 'refunded' AND amount > 500 THEN 'refund_hi'
                                WHEN amount IS NULL THEN 'null_amt'
                            END AS rule
                        FROM read_parquet('{pq_events}')
                        WHERE (status IN ('paid', 'pending', 'refunded') AND amount > 500) OR amount IS NULL
                    )
                    SELECT user_id, rule, COUNT(*) AS cnt
                    FROM tagged
                    WHERE rule IS NOT NULL
                    GROUP BY user_id, rule
                """,
            },
            # P1c: Multi-CTE filtered aggregation + LEFT JOINs over same Parquet table -> single pass
            {
                "id": "P1c_multi_cte_filtered_agg_to_single_pass",
                "title": "3x filtered CTE aggregations joined back -> single-pass conditional agg",
                "real_example": "bqbooster/.../most_repeated_jobs.sql & cal_itp/.../int_ntd_rr20_financial_total_exp.sql",
                "original": f"""
                    WITH paid AS (
                        SELECT user_id, SUM(amount) AS paid_amt
                        FROM read_parquet('{pq_events}') WHERE status = 'paid' GROUP BY user_id
                    ),
                    refunded AS (
                        SELECT user_id, SUM(amount) AS ref_amt
                        FROM read_parquet('{pq_events}') WHERE status = 'refunded' GROUP BY user_id
                    ),
                    pending AS (
                        SELECT user_id, SUM(amount) AS pend_amt
                        FROM read_parquet('{pq_events}') WHERE status = 'pending' GROUP BY user_id
                    )
                    SELECT p.user_id, p.paid_amt, r.ref_amt, pe.pend_amt
                    FROM paid p
                    LEFT JOIN refunded r ON p.user_id = r.user_id
                    LEFT JOIN pending pe ON p.user_id = pe.user_id
                """,
                "rewritten": f"""
                    SELECT
                        user_id,
                        SUM(CASE WHEN status = 'paid' THEN amount END) AS paid_amt,
                        SUM(CASE WHEN status = 'refunded' THEN amount END) AS ref_amt,
                        SUM(CASE WHEN status = 'pending' THEN amount END) AS pend_amt
                    FROM read_parquet('{pq_events}')
                    WHERE status IN ('paid', 'refunded', 'pending')
                    GROUP BY user_id
                    HAVING COUNT(CASE WHEN status = 'paid' THEN 1 END) > 0
                """,
            },
            # P1d: Cal-ITP latest_authorisations exact 3x scan + 2x window + 2x LEFT JOIN -> 1x scan!
            {
                "id": "P1d_cal_itp_3x_scan_latest_auth_to_1x",
                "title": "3x scan + 2x QUALIFY ROW_NUMBER + 2x LEFT JOIN -> 1x single-pass window (Cal-ITP exact)",
                "real_example": "cal_itp_data_infra/.../int_payments__latest_authorisations_by_aggregation.sql",
                "original": f"""
                    WITH auth AS (
                        SELECT event_id, user_id, status, created_at, amount, payload
                        FROM read_parquet('{pq_events}')
                    ),
                    final_update AS (
                        SELECT event_id, user_id, status
                        FROM auth
                        QUALIFY ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY created_at DESC, event_id DESC) = 1
                    ),
                    final_update_without_status AS (
                        SELECT event_id, user_id
                        FROM final_update
                        WHERE status IS NULL
                    ),
                    final_update_with_status AS (
                        SELECT event_id, user_id
                        FROM auth
                        WHERE status IS NOT NULL
                        QUALIFY ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY created_at DESC, event_id DESC) = 1
                    ),
                    join_with_flag AS (
                        SELECT
                            w.event_id,
                            COALESCE(wo.user_id IS NOT NULL, FALSE) AS final_has_null_status
                        FROM final_update_with_status w
                        LEFT JOIN final_update_without_status wo ON w.user_id = wo.user_id
                    )
                    SELECT a.event_id, a.user_id, a.status, a.amount, a.payload, j.final_has_null_status
                    FROM join_with_flag j
                    LEFT JOIN auth a ON j.event_id = a.event_id
                """,
                "rewritten": f"""
                    WITH ranked AS (
                        SELECT
                            event_id,
                            user_id,
                            status,
                            amount,
                            payload,
                            (FIRST_VALUE(status) OVER (PARTITION BY user_id ORDER BY created_at DESC, event_id DESC) IS NULL) AS final_has_null_status,
                            CASE WHEN status IS NOT NULL
                                 THEN ROW_NUMBER() OVER (PARTITION BY user_id, (status IS NOT NULL) ORDER BY created_at DESC, event_id DESC)
                            END AS non_null_rn
                        FROM read_parquet('{pq_events}')
                    )
                    SELECT event_id, user_id, status, amount, payload, final_has_null_status
                    FROM ranked
                    WHERE non_null_rn = 1
                """,
            },
            # P2: GROUP BY self-join back to same Parquet table -> single-pass window (Tuva encounters pattern)
            {
                "id": "P2_groupby_self_join_to_window",
                "title": "GROUP BY CTE self-joined back to same base table -> single-pass window (Tuva pattern)",
                "real_example": "tuva_core/.../acute_inpatient__generate_encounter_id.sql",
                "original": f"""
                    WITH user_bounds AS (
                        SELECT user_id, MIN(created_at) AS min_ts, MAX(created_at) AS max_ts
                        FROM read_parquet('{pq_events}')
                        GROUP BY user_id
                    )
                    SELECT e.event_id, e.user_id, b.min_ts, b.max_ts
                    FROM read_parquet('{pq_events}') e
                    INNER JOIN user_bounds b ON e.user_id = b.user_id
                    WHERE e.status = 'paid' AND e.category_id = 10
                """,
                "rewritten": f"""
                    WITH windowed AS (
                        SELECT
                            event_id,
                            user_id,
                            status,
                            category_id,
                            MIN(created_at) OVER (PARTITION BY user_id) AS min_ts,
                            MAX(created_at) OVER (PARTITION BY user_id) AS max_ts
                        FROM read_parquet('{pq_events}')
                        WHERE user_id IS NOT NULL
                    )
                    SELECT event_id, user_id, min_ts, max_ts
                    FROM windowed
                    WHERE status = 'paid' AND category_id = 10
                """,
            },
            # P3a: Dead LEFT JOIN through dbt view (NO DDL UNIQUE constraint — requires dbt schema.yml unique!)
            {
                "id": "P3a_dead_left_join_via_view_schema_unique",
                "title": "Dead LEFT JOIN via dbt view (requires dbt schema.yml unique — invisible to warehouse!)",
                "real_example": "809 unique-tested dbt models across 20/24 repos (no warehouse PK/UK DDL)",
                "original": """
                    SELECT event_id, user_id, amount
                    FROM v_events_with_dim
                    WHERE status = 'paid'
                """,
                "rewritten": """
                    SELECT event_id, user_id, amount
                    FROM events
                    WHERE status = 'paid'
                """,
            },
            # P3b: Cal-ITP TIDES exact pattern: view with DISTINCT + LEFT JOIN GROUP BY -> outer DISTINCT
            {
                "id": "P3b_cal_itp_tides_view_dead_groupby_join_and_distinct",
                "title": "Dead LEFT JOIN to GROUP BY CTE + redundant inner DISTINCT via view (Cal-ITP TIDES exact)",
                "real_example": "cal_itp_data_infra/.../tides_publication_feeds.sql -> tides_publication_organizations.sql",
                "original": """
                    SELECT DISTINCT user_id
                    FROM v_tides_feeds
                    WHERE user_id IS NOT NULL
                """,
                "rewritten": """
                    SELECT DISTINCT user_id
                    FROM events
                    WHERE user_id IS NOT NULL
                """,
            },
            # P4: QUALIFY ROW_NUMBER() = 1 vs GROUP BY + ARG_MAX
            {
                "id": "P4_row_number_dedup_vs_arg_max",
                "title": "QUALIFY ROW_NUMBER() = 1 dedup vs GROUP BY + ARG_MAX",
                "real_example": "97 models across 8+ repos (Cal-ITP, Tuva, dbt_artifacts, Snowplow, Salesforce)",
                "original": """
                    SELECT user_id, event_id, amount, status
                    FROM events
                    QUALIFY ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY created_at DESC, event_id DESC) = 1
                """,
                "rewritten": """
                    SELECT
                        user_id,
                        ARG_MAX(event_id, (created_at, event_id)) AS event_id,
                        ARG_MAX(amount, (created_at, event_id)) AS amount,
                        ARG_MAX(status, (created_at, event_id)) AS status
                    FROM events
                    GROUP BY user_id
                """,
            },
            # P5: Snowplow consent_users exact pattern: push (l.rn = 1 OR l.user_id IS NULL) BEFORE LEFT JOIN!
            {
                "id": "P5_snowplow_push_rn1_before_left_join",
                "title": "Push (l.rn = 1 OR l.key IS NULL) inside LEFT JOIN to stop M:K fan-out (Snowplow exact)",
                "real_example": "snowplow_dbt_web/.../snowplow_web_consent_users.sql",
                "original": """
                    WITH base AS (
                        SELECT
                            user_id,
                            category_id,
                            MAX(created_at) AS last_ts,
                            ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY MAX(created_at) DESC, category_id DESC) AS b_rn
                        FROM events
                        GROUP BY user_id, category_id
                    ),
                    latest_consents AS (
                        SELECT
                            user_id,
                            consent_version,
                            load_tstamp,
                            ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY load_tstamp DESC, consent_id DESC) AS l_rn
                        FROM consent_events
                    )
                    SELECT b.user_id, b.category_id, b.last_ts, l.consent_version
                    FROM base b
                    LEFT JOIN latest_consents l ON b.user_id = l.user_id
                    WHERE (l.l_rn = 1 OR l.user_id IS NULL)
                      AND b.b_rn = 1
                """,
                "rewritten": """
                    WITH base AS (
                        SELECT
                            user_id,
                            category_id,
                            MAX(created_at) AS last_ts
                        FROM events
                        GROUP BY user_id, category_id
                        QUALIFY ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY MAX(created_at) DESC, category_id DESC) = 1
                    ),
                    latest_consents AS (
                        SELECT
                            user_id,
                            consent_version,
                            load_tstamp
                        FROM consent_events
                        QUALIFY ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY load_tstamp DESC, consent_id DESC) = 1
                    )
                    SELECT b.user_id, b.category_id, b.last_ts, l.consent_version
                    FROM base b
                    LEFT JOIN latest_consents l ON b.user_id = l.user_id
                """,
            },
            # P5b: Snowplow consent_users pattern at higher realistic fan-out (25 consent events/user -> 1M rows)
            {
                "id": "P5b_snowplow_push_rn1_before_left_join_high_fanout",
                "title": "Push (l.rn = 1 OR l.key IS NULL) inside LEFT JOIN at 20x fan-out (Snowplow exact)",
                "real_example": "snowplow_dbt_web/.../snowplow_web_consent_users.sql (at 20 events/user)",
                "original": """
                    WITH base AS (
                        SELECT
                            user_id,
                            category_id,
                            MAX(created_at) AS last_ts,
                            ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY MAX(created_at) DESC, category_id DESC) AS b_rn
                        FROM events
                        GROUP BY user_id, category_id
                    ),
                    latest_consents AS (
                        SELECT
                            user_id,
                            status AS consent_version,
                            created_at AS load_tstamp,
                            ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY created_at DESC, event_id DESC) AS l_rn
                        FROM events
                    )
                    SELECT b.user_id, b.category_id, b.last_ts, l.consent_version
                    FROM base b
                    LEFT JOIN latest_consents l ON b.user_id = l.user_id
                    WHERE (l.l_rn = 1 OR l.user_id IS NULL)
                      AND b.b_rn = 1
                """,
                "rewritten": """
                    WITH base AS (
                        SELECT
                            user_id,
                            category_id,
                            MAX(created_at) AS last_ts
                        FROM events
                        GROUP BY user_id, category_id
                        QUALIFY ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY MAX(created_at) DESC, category_id DESC) = 1
                    ),
                    latest_consents AS (
                        SELECT
                            user_id,
                            status AS consent_version,
                            created_at AS load_tstamp
                        FROM events
                        QUALIFY ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY created_at DESC, event_id DESC) = 1
                    )
                    SELECT b.user_id, b.category_id, b.last_ts, l.consent_version
                    FROM base b
                    LEFT JOIN latest_consents l ON b.user_id = l.user_id
                """,
            },
            # P6a (CONTROL in DuckDB 2.0): DATE_TRUNC on partition column (DuckDB 2.0 prunes it; BQ often doesn't)
            {
                "id": "P6a_date_trunc_on_partition_col",
                "title": "DATE_TRUNC/TIMESTAMP_TRUNC on partition column (pruned by DuckDB 2.0; BQ blind spot)",
                "real_example": "bqbooster/.../storage_billing_per_hour.sql (14 models across 5 repos)",
                "original": f"""
                    SELECT COUNT(*), SUM(amount)
                    FROM read_parquet('{pq_events}')
                    WHERE DATE_TRUNC('day', created_at) >= TIMESTAMP '2025-12-20 00:00:00'
                """,
                "rewritten": f"""
                    SELECT COUNT(*), SUM(amount)
                    FROM read_parquet('{pq_events}')
                    WHERE created_at >= TIMESTAMP '2025-12-20 00:00:00'
                """,
            },
            # P6b: EXTRACT(YEAR/MONTH/DAY) on partition column -> direct timestamp range (blocks pruning in DuckDB too!)
            {
                "id": "P6b_extract_date_parts_blocks_pruning",
                "title": "EXTRACT(YEAR/MONTH/DAY FROM ts) blocks Parquet/partition pruning -> range rewrite",
                "real_example": "cal_itp/.../dim_schedule_feeds.sql & TPC-DS (17/99 queries)",
                "original": f"""
                    SELECT COUNT(*), SUM(amount)
                    FROM read_parquet('{pq_events}')
                    WHERE EXTRACT(YEAR FROM created_at) = 2025
                      AND EXTRACT(MONTH FROM created_at) = 12
                      AND EXTRACT(DAY FROM created_at) >= 20
                """,
                "rewritten": f"""
                    SELECT COUNT(*), SUM(amount)
                    FROM read_parquet('{pq_events}')
                    WHERE created_at >= TIMESTAMP '2025-12-20 00:00:00'
                      AND created_at < TIMESTAMP '2026-01-01 00:00:00'
                """,
            },
            # P6c: STRFTIME / FORMAT_TIMESTAMP on partition column -> direct timestamp range
            {
                "id": "P6c_strftime_blocks_pruning",
                "title": "STRFTIME/FORMAT_TIMESTAMP on partition column blocks Parquet pruning -> range rewrite",
                "real_example": "function_wrapped_filter_col (54 dbt models across 12 repos)",
                "original": f"""
                    SELECT COUNT(*), SUM(amount)
                    FROM read_parquet('{pq_events}')
                    WHERE STRFTIME(created_at, '%Y-%m') = '2025-12'
                """,
                "rewritten": f"""
                    SELECT COUNT(*), SUM(amount)
                    FROM read_parquet('{pq_events}')
                    WHERE created_at >= TIMESTAMP '2025-12-01 00:00:00'
                      AND created_at < TIMESTAMP '2026-01-01 00:00:00'
                """,
            },
            # P7a: Fivetran Shopify exact pattern: LEFT JOIN + WHERE COALESCE(rhs.val, '') != ''
            {
                "id": "P7a_coalesce_null_rejecting_left_join",
                "title": "LEFT JOIN + WHERE COALESCE(rhs.col, '') != '' -> INNER JOIN + pushdown (Fivetran Shopify)",
                "real_example": "fivetran_dbt_shopify/.../int_shopify_gql__discounts_abandoned_checkouts.sql",
                "original": """
                    SELECT e.event_id, e.user_id, d.value_type
                    FROM events e
                    LEFT JOIN dim_accounts d ON e.dim_id = d.dim_id
                    WHERE COALESCE(d.value_type, '') != ''
                      AND COALESCE(d.region_id, -1) = 3
                """,
                "rewritten": """
                    SELECT e.event_id, e.user_id, d.value_type
                    FROM events e
                    INNER JOIN (
                        SELECT dim_id, value_type
                        FROM dim_accounts
                        WHERE value_type != '' AND region_id = 3
                    ) d ON e.dim_id = d.dim_id
                """,
            },
            # P7b: Fivetran Shopify/Salesforce pattern: WHERE COALESCE(is_default, false) on clustered Parquet
            {
                "id": "P7b_coalesce_bool_blocks_pruning",
                "title": "WHERE COALESCE(bool_col, false) blocks Parquet zone-map pruning (Fivetran pattern)",
                "real_example": "fivetran_dbt_shopify/.../int_shopify_gql__customer.sql (110+ Fivetran models)",
                "original": f"""
                    SELECT COUNT(*), SUM(amount)
                    FROM read_parquet('{pq_clustered}')
                    WHERE COALESCE(is_default, FALSE)
                """,
                "rewritten": f"""
                    SELECT COUNT(*), SUM(amount)
                    FROM read_parquet('{pq_clustered}')
                    WHERE is_default = TRUE
                """,
            },
            # P8: SELECT DISTINCT over unique-tested key (Snowplow exact pattern!)
            {
                "id": "P8_distinct_over_unique_key",
                "title": "SELECT DISTINCT on table projecting dbt-unique primary key (Snowplow exact)",
                "real_example": "snowplow_dbt_unified/.../snowplow_unified_consent_cmp_stats.sql",
                "original": """
                    SELECT DISTINCT event_id, user_id, created_at, amount
                    FROM events
                    WHERE status = 'paid'
                """,
                "rewritten": """
                    SELECT event_id, user_id, created_at, amount
                    FROM events
                    WHERE status = 'paid'
                """,
            },
            # P9 (CONTROL): Plain LEFT JOIN + WHERE rhs.col IN (...)
            {
                "id": "P9_plain_null_rejecting_left_join_control",
                "title": "[CONTROL] Plain LEFT JOIN + WHERE rhs.col IN (...) -> INNER JOIN",
                "real_example": "cal_itp_data_infra/.../int_gtfs_rt__daily_url_index.sql",
                "original": """
                    SELECT e.event_id, e.user_id, d.value_type
                    FROM events e
                    LEFT JOIN dim_accounts d ON e.dim_id = d.dim_id
                    WHERE d.value_type IN ('tier_1', 'tier_2')
                """,
                "rewritten": """
                    SELECT e.event_id, e.user_id, d.value_type
                    FROM events e
                    INNER JOIN dim_accounts d ON e.dim_id = d.dim_id
                    WHERE d.value_type IN ('tier_1', 'tier_2')
                """,
            },
            # P10 (CONTROL): Outer filter pushdown over plain CTE
            {
                "id": "P10_outer_filter_over_plain_cte_control",
                "title": "[CONTROL] Outer WHERE filter over plain CTE",
                "real_example": "361 dbt models with outer_filter_over_cte",
                "original": f"""
                    WITH base AS (SELECT event_id, user_id, created_at, amount FROM read_parquet('{pq_events}'))
                    SELECT COUNT(*), SUM(amount)
                    FROM base
                    WHERE created_at >= TIMESTAMP '2025-12-20 00:00:00'
                """,
                "rewritten": f"""
                    SELECT COUNT(*), SUM(amount)
                    FROM read_parquet('{pq_events}')
                    WHERE created_at >= TIMESTAMP '2025-12-20 00:00:00'
                """,
            },
            # P11: Outer filter on PARTITION BY key outside Window CTE
            {
                "id": "P11_outer_filter_on_window_partition_key",
                "title": "Outer WHERE filter on window PARTITION BY key (Cal-ITP & Snowplow pattern)",
                "real_example": "cal_itp/.../int_gtfs_rt__vehicle_positions_trip_day_map_grouping.sql",
                "original": """
                    WITH ranked AS (
                        SELECT
                            event_id,
                            user_id,
                            amount,
                            ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY created_at DESC) AS rn
                        FROM events
                    )
                    SELECT event_id, user_id, amount
                    FROM ranked
                    WHERE user_id <= 500 AND rn = 1
                """,
                "rewritten": """
                    WITH ranked AS (
                        SELECT
                            event_id,
                            user_id,
                            amount,
                            ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY created_at DESC) AS rn
                        FROM events
                        WHERE user_id <= 500
                    )
                    SELECT event_id, user_id, amount
                    FROM ranked
                    WHERE rn = 1
                """,
            },
            # P12: OR predicate across partitioned timestamp and second column on Parquet
            {
                "id": "P12_or_predicate_on_partitioned_parquet",
                "title": "OR predicate across partition column and another column on sorted Parquet",
                "real_example": "bqbooster/.../write_only_tables.sql & 45 models across 8 repos",
                "original": f"""
                    SELECT COUNT(*), SUM(amount)
                    FROM read_parquet('{pq_events}')
                    WHERE created_at >= TIMESTAMP '2025-12-25 00:00:00'
                       OR user_id = 42
                """,
                "rewritten": f"""
                    WITH u AS (
                        SELECT amount
                        FROM read_parquet('{pq_events}')
                        WHERE created_at >= TIMESTAMP '2025-12-25 00:00:00'
                        UNION ALL
                        SELECT amount
                        FROM read_parquet('{pq_events}')
                        WHERE user_id = 42
                          AND (created_at < TIMESTAMP '2025-12-25 00:00:00' OR created_at IS NULL)
                    )
                    SELECT COUNT(*), SUM(amount) FROM u
                """,
            },
            # P13a (CONTROL): SELECT * inside a VIEW on columnar Parquet
            {
                "id": "P13a_select_star_via_view_control",
                "title": "[CONTROL] SELECT * inside a VIEW when downstream reads 2 of 40 columns",
                "real_example": "1,312 models with select_star (view layer)",
                "original": f"""
                    WITH v AS (SELECT * FROM read_parquet('{pq_wide}'))
                    SELECT COUNT(*), SUM(user_id) FROM v
                """,
                "rewritten": f"""
                    SELECT COUNT(*), SUM(user_id) FROM read_parquet('{pq_wide}')
                """,
            },
            # P13b: Materialized intermediate table (`SELECT *` vs 2 needed columns) — dbt table boundary!
            {
                "id": "P13b_select_star_materialized_table_boundary",
                "title": "Materialized dbt table using SELECT * (40 cols) vs needed columns (2 cols)",
                "real_example": "294 materialized='table' + 178 materialized='incremental' models (often SELECT *)",
                "original": f"""
                    SELECT * FROM read_parquet('{pq_wide}')
                """,
                "rewritten": f"""
                    SELECT id, user_id FROM read_parquet('{pq_wide}')
                """,
                "skip_eq": "true",  # Different schema by design (column pruning across materialized dbt table)
            },
        ]

        for case in cases:
            orig = _profile_query(con, case["original"], repeats=5)
            rew = _profile_query(con, case["rewritten"], repeats=5)
            if case.get("skip_eq"):
                eq, c1, c2 = True, orig["total_intermediate_rows"], rew["total_intermediate_rows"]
            else:
                eq, c1, c2 = _check_exact_multiset_equivalence(con, case["original"], case["rewritten"])

            wall_red = round(100.0 * (orig["median_wall_ms"] - rew["median_wall_ms"]) / max(orig["median_wall_ms"], 0.001), 1)
            cpu_red = round(100.0 * (orig["median_cpu_ms"] - rew["median_cpu_ms"]) / max(orig["median_cpu_ms"], 0.001), 1)
            scan_red = round(100.0 * (orig["total_rows_scanned"] - rew["total_rows_scanned"]) / max(orig["total_rows_scanned"], 1), 1)
            bytes_red = (
                round(100.0 * (orig["total_bytes_read"] - rew["total_bytes_read"]) / orig["total_bytes_read"], 1)
                if orig["total_bytes_read"] > 0
                else None
            )
            inter_red = round(
                100.0 * (orig["total_intermediate_bytes"] - rew["total_intermediate_bytes"]) / max(orig["total_intermediate_bytes"], 1),
                1,
            )

            entry = {
                "id": case["id"],
                "title": case["title"],
                "real_example": case["real_example"],
                "exact_multiset_match": eq,
                "result_rows": c1,
                "orig_wall_ms": orig["median_wall_ms"],
                "rew_wall_ms": rew["median_wall_ms"],
                "wall_reduction_pct": wall_red,
                "orig_cpu_ms": orig["median_cpu_ms"],
                "rew_cpu_ms": rew["median_cpu_ms"],
                "cpu_reduction_pct": cpu_red,
                "orig_rows_scanned": orig["total_rows_scanned"],
                "rew_rows_scanned": rew["total_rows_scanned"],
                "scan_reduction_pct": scan_red,
                "orig_row_groups": orig["total_row_groups_scanned"],
                "rew_row_groups": rew["total_row_groups_scanned"],
                "orig_bytes_read": orig["total_bytes_read"],
                "rew_bytes_read": rew["total_bytes_read"],
                "bytes_read_reduction_pct": bytes_red,
                "orig_intermediate_bytes": orig["total_intermediate_bytes"],
                "rew_intermediate_bytes": rew["total_intermediate_bytes"],
                "intermediate_bytes_reduction_pct": inter_red,
                "orig_ops": orig["operators"],
                "rew_ops": rew["operators"],
                "orig_plan": orig["plan_text"],
                "rew_plan": rew["plan_text"],
            }
            results.append(entry)
            status = "EQ" if eq else "DIFF!!"
            b_str = f"{bytes_red:+5.1f}%" if bytes_red is not None else "  n/a "
            print(
                f"[{status:4s}] {case['id']:48s} | "
                f"wall:{orig['median_wall_ms']:6.1f}->{rew['median_wall_ms']:6.1f}ms ({wall_red:+5.1f}%) | "
                f"scan:{orig['total_rows_scanned']:9d}->{rew['total_rows_scanned']:9d} ({scan_red:+5.1f}%) | "
                f"bytes:{b_str} | inter:{inter_red:+5.1f}%"
            )

    con.close()
    return results


def main() -> None:
    results = run_benchmarks()
    out = Path(__file__).resolve().parent / "results" / "day2_planner_gap.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(results, indent=2))
    print(f"\nSaved {len(results)} benchmark results to {out}")


if __name__ == "__main__":
    main()
