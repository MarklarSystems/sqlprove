"""Tests for dbt schema.yml constraint loading, verified rewrite engine, and DuckDB cost gating."""

import duckdb

from sqlprove.fuzzer import differential_fuzz
from sqlprove.prover import ProofStatus
from sqlprove.rewrites import only_verified, only_verified_and_cheaper, verify_rewrites, verify_rewrites_with_ctes
from sqlprove.schema import ColumnSpec, Schema, TableSpec, parse_dbt_schema_yml_text


def test_dbt_schema_yml_parser_classic_and_v18_and_zero_indent() -> None:
    yml = """
version: 2

models:
- name: dim_customers
  columns:
  - name: customer_id
    data_tests:
    - unique
    - not_null
- name: fct_orders
  tests:
  - dbt_utils.unique_combination_of_columns:
      combination_of_columns:
        - order_id
        - line_num
  columns:
  - name: customer_id
    tests:
    - not_null
    - relationships:
        to: ref('dim_customers')
        field: customer_id
"""
    parsed = parse_dbt_schema_yml_text(yml)
    assert "dim_customers" in parsed
    assert parsed["dim_customers"].not_null_columns == ("customer_id",)
    assert parsed["dim_customers"].unique_keys == (("customer_id",),)

    assert "fct_orders" in parsed
    assert ("order_id", "line_num") in parsed["fct_orders"].unique_keys
    assert parsed["fct_orders"].not_null_columns == ("customer_id",)
    assert len(parsed["fct_orders"].foreign_keys) == 1
    fk = parsed["fct_orders"].foreign_keys[0]
    assert fk.columns == ("customer_id",)
    assert fk.ref_table == "dim_customers"
    assert fk.ref_columns == ("customer_id",)

    # Overlay dbt schema.yml constraints onto a bare warehouse schema (no DDL constraints!)
    bare = Schema(
        tables={
            "dim_customers": TableSpec(
                "dim_customers",
                (ColumnSpec("customer_id", "INT", True), ColumnSpec("tier", "INT", True)),
            ),
            "fct_orders": TableSpec(
                "fct_orders",
                (
                    ColumnSpec("order_id", "INT", True),
                    ColumnSpec("line_num", "INT", True),
                    ColumnSpec("customer_id", "INT", True),
                    ColumnSpec("amount", "INT", True),
                ),
            ),
        }
    )
    sql_inner = "SELECT f.order_id, f.amount FROM fct_orders f INNER JOIN dim_customers c ON f.customer_id = c.customer_id"
    # Without dbt schema.yml, dropping INNER JOIN is REJECTED!
    assert only_verified(verify_rewrites(sql_inner, bare, bound=2)) == []

    # With dbt schema.yml overlaid, dropping INNER JOIN is ALGEBRAICALLY_PROVEN!
    enriched = bare.with_dbt_constraints(parsed)
    verified = only_verified(verify_rewrites(sql_inner, enriched, bound=2))
    assert len(verified) == 1
    assert verified[0].verification.status == ProofStatus.ALGEBRAICALLY_PROVEN
    assert "JOIN" not in verified[0].rewritten_sql.upper()
    assert differential_fuzz(sql_inner, verified[0].rewritten_sql, enriched, trials=150) is None


def test_rewrites_cover_day2_top_patterns_with_zero_false_positives() -> None:
    schema = Schema(
        tables={
            "events": TableSpec(
                "events",
                (
                    ColumnSpec("event_id", "INT", False),
                    ColumnSpec("user_id", "INT", False),
                    ColumnSpec("dim_id", "INT", False),
                    ColumnSpec("status", "STRING", True),
                    ColumnSpec("is_default", "BOOL", True),
                    ColumnSpec("is_deleted", "BOOL", False),
                    ColumnSpec("created_at", "TIMESTAMP", True),
                    ColumnSpec("amount", "INT", True),
                ),
                primary_key=("event_id",),
            ),
            "dim": TableSpec(
                "dim",
                (
                    ColumnSpec("dim_id", "INT", False),
                    ColumnSpec("org_name", "STRING", True),
                    ColumnSpec("value_type", "STRING", True),
                ),
                primary_key=("dim_id",),
            ),
        }
    )

    queries = [
        # 1. Cal-ITP TIDES view collapse (dead GROUP BY LEFT JOIN + nested DISTINCT)
        (
            "WITH feed_days AS (SELECT DISTINCT user_id, dim_id FROM events), "
            "feed_meta AS (SELECT dim_id, MAX(org_name) AS org FROM dim GROUP BY dim_id), "
            "v AS (SELECT fd.user_id, fm.org FROM feed_days fd LEFT JOIN feed_meta fm ON fd.dim_id = fm.dim_id) "
            "SELECT DISTINCT user_id FROM v WHERE user_id IS NOT NULL",
            "collapse_view_dead_left_join_and_nested_distinct",
            ProofStatus.ALGEBRAICALLY_PROVEN,
        ),
        # 2. Snowplow DISTINCT over NOT NULL PK
        (
            "SELECT DISTINCT event_id, user_id, amount FROM events WHERE status = 'paid'",
            "drop_redundant_distinct_on_unique_key",
            ProofStatus.ALGEBRAICALLY_PROVEN,
        ),
        # 3. Fivetran COALESCE(is_default, FALSE) -> is_default = TRUE
        (
            "SELECT event_id FROM events WHERE COALESCE(is_default, FALSE)",
            "unwrap_coalesce_bool_true",
            ProofStatus.ALGEBRAICALLY_PROVEN,
        ),
        # 4. Fivetran NOT COALESCE(is_deleted, FALSE) -> is_deleted = FALSE (NOT NULL!)
        (
            "SELECT event_id FROM events WHERE NOT COALESCE(is_deleted, FALSE)",
            "unwrap_not_coalesce_not_null",
            ProofStatus.ALGEBRAICALLY_PROVEN,
        ),
        # 5. Disjunctive OR -> disjoint UNION ALL (with exact IS NULL guard because created_at is nullable!)
        (
            "SELECT event_id, amount FROM events WHERE created_at >= TIMESTAMP '2025-12-25 00:00:00' OR user_id = 42",
            "split_or_to_disjoint_union_all_null_safe",
            ProofStatus.ALGEBRAICALLY_PROVEN,
        ),
        # 6. EXTRACT(YEAR/MONTH/DAY) -> exact half-open timestamp range
        (
            "SELECT event_id FROM events WHERE EXTRACT(YEAR FROM created_at) = 2025 AND EXTRACT(MONTH FROM created_at) = 12 AND EXTRACT(DAY FROM created_at) >= 20",
            "rewrite_date_extractor_to_range",
            ProofStatus.ALGEBRAICALLY_PROVEN,
        ),
        # 7. QuickBooks 2x repeated CTE UNION ALL -> CROSS JOIN VALUES (now ALGEBRAICALLY_PROVEN via A8!)
        (
            "WITH j AS (SELECT event_id, user_id, dim_id, amount FROM events WHERE amount IS NOT NULL) "
            "SELECT event_id, user_id AS acct, amount, 'debit' AS tx_type FROM j "
            "UNION ALL "
            "SELECT event_id, dim_id AS acct, amount, 'credit' AS tx_type FROM j",
            "collapse_repeated_cte_union_all",
            ProofStatus.ALGEBRAICALLY_PROVEN,
        ),
        # 8. Multi-CTE filtered agg -> single pass (user_id is NOT NULL!)
        (
            "WITH a AS (SELECT user_id, SUM(amount) AS s1 FROM events WHERE status = 'paid' GROUP BY user_id), "
            "b AS (SELECT user_id, SUM(amount) AS s2 FROM events WHERE status = 'refunded' GROUP BY user_id) "
            "SELECT a.user_id, a.s1, b.s2 FROM a LEFT JOIN b ON a.user_id = b.user_id",
            "collapse_multi_cte_filtered_agg",
            ProofStatus.BOUNDED_VERIFIED,
        ),
        # 9. Disjoint 3-branch UNION ALL GROUP BY -> single pass (ALGEBRAICALLY_PROVEN via A9!)
        (
            "SELECT user_id, 'paid_hi' AS rule, COUNT(*) AS cnt FROM events WHERE status = 'paid' AND amount > 0 GROUP BY user_id "
            "UNION ALL "
            "SELECT user_id, 'pend_hi' AS rule, COUNT(*) AS cnt FROM events WHERE status = 'pending' AND amount > 0 GROUP BY user_id "
            "UNION ALL "
            "SELECT user_id, 'ref_hi' AS rule, COUNT(*) AS cnt FROM events WHERE status = 'refunded' AND amount > 0 GROUP BY user_id",
            "collapse_disjoint_union_all_group_by",
            ProofStatus.ALGEBRAICALLY_PROVEN,
        ),
    ]

    for sql, expected_rule, expected_status in queries:
        cands = verify_rewrites(sql, schema, bound=2)
        verified = only_verified(cands)
        matched = [c for c in verified if c.rule == expected_rule]
        assert matched, f"Expected verified rule '{expected_rule}' for: {sql}\nGot: {[(c.rule, c.verification.status, c.verification.reason) for c in cands]}"
        assert matched[0].verification.status == expected_status
        # Every verified rewrite MUST have 0 false positives under randomized NULL/duplicate fuzzing!
        assert differential_fuzz(sql, matched[0].rewritten_sql, schema, trials=150) is None


def test_cost_gated_verified_rewrite_in_duckdb() -> None:
    con = duckdb.connect(":memory:")
    con.execute("CREATE TABLE events AS SELECT i AS event_id, (i % 1000) AS user_id, i * 2 AS amount FROM range(1, 50001) t(i)")
    schema = Schema(
        tables={
            "events": TableSpec(
                "events",
                (
                    ColumnSpec("event_id", "INT", False),
                    ColumnSpec("user_id", "INT", False),
                    ColumnSpec("amount", "INT", False),
                ),
                primary_key=("event_id",),
            )
        }
    )
    sql = "SELECT DISTINCT event_id, user_id, amount FROM events"
    cands = verify_rewrites(sql, schema, con=con, bound=2)
    cheaper = only_verified_and_cheaper(cands)
    assert len(cheaper) == 1
    assert cheaper[0].orig_cost is not None and cheaper[0].rew_cost is not None
    assert cheaper[0].rew_cost.intermediate_bytes < cheaper[0].orig_cost.intermediate_bytes
    con.close()


def test_cte_congruence_rewrites_and_same_col_or_guard() -> None:
    schema = Schema(
        tables={
            "events": TableSpec(
                "events",
                (
                    ColumnSpec("event_id", "INT", False),
                    ColumnSpec("user_id", "INT", False),
                    ColumnSpec("status", "STRING", True),
                    ColumnSpec("is_default", "BOOL", True),
                ),
                primary_key=("event_id",),
            )
        }
    )
    # Real dbt style: optimization target lives inside a CTE while outer SELECT is SELECT * FROM final
    sql = (
        "WITH filtered AS (SELECT event_id, user_id, status FROM events WHERE COALESCE(is_default, FALSE)), "
        "dedup AS (SELECT DISTINCT event_id, user_id FROM filtered) "
        "SELECT * FROM dedup"
    )
    verified = only_verified(verify_rewrites_with_ctes(sql, schema, bound=2))
    rules = {c.rule for c in verified}
    assert "cte[filtered]:unwrap_coalesce_bool_true" in rules
    assert "cte[dedup]:drop_redundant_distinct_on_unique_key" in rules
    for c in verified:
        assert c.verification.status == ProofStatus.ALGEBRAICALLY_PROVEN
        assert differential_fuzz(sql, c.rewritten_sql, schema, trials=100) is None

    # Same-column OR (`status <> 'DELETED' OR status IS NULL`) must NOT be proposed for UNION ALL split
    same_col_or = "SELECT event_id FROM events WHERE status <> 'DELETED' OR status IS NULL"
    assert verify_rewrites(same_col_or, schema, bound=2) == []

