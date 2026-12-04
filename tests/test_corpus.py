"""Tests for dbt/SQL corpus pattern scanning."""

from pathlib import Path

from sqlprove.corpus import preprocess_dbt_sql, scan_directory


def test_preprocess_dbt_macros() -> None:
    raw = """
    {# header comment #}
    {{ config(materialized='table', incremental_strategy=default_incremental_strategy()) }}
    SELECT CAST(o.id AS {{ dbt.type_string() }}) AS id
    FROM {{ ref('stg_orders') }} o
    LEFT JOIN {{ source('raw', 'customers') }} c ON o.customer_id = c.id
    {% if is_incremental() %}
    WHERE o.updated_at >= '2025-01-01'
    {% else %}
    WHERE o.updated_at >= '2020-01-01'
    {% endif %}
    """
    cleaned = preprocess_dbt_sql(raw)
    assert "__dbt_ref_stg_orders" in cleaned
    assert "__dbt_src_raw_customers" in cleaned
    assert "AS STRING" in cleaned
    assert "2020-01-01" not in cleaned
    assert "config" not in cleaned
    assert "header comment" not in cleaned


def test_scan_samples_directory(tmp_path: Path) -> None:
    sample = tmp_path / "mart_orders.sql"
    sample.write_text(
        """
        {{ config(materialized='view') }}
        WITH a AS (SELECT id, customer_id FROM {{ ref('orders') }}),
             b AS (SELECT id, customer_id FROM {{ ref('orders') }})
        SELECT DISTINCT a.customer_id, COUNT(*) AS cnt
        FROM a
        LEFT JOIN {{ ref('customers') }} c ON a.customer_id = c.id
        GROUP BY a.customer_id
        """
    )
    report = scan_directory(tmp_path, dialect="bigquery")
    assert report.total_files == 1
    assert report.parsed_files == 1
    assert report.pattern_counts["repeated_base_table_scan"] == 1
    assert report.pattern_counts["distinct_with_group_by"] == 1
    assert report.pattern_counts["potentially_unused_left_join"] == 1
    assert report.pattern_counts["unused_left_join_strict"] == 1


def test_scan_advanced_cost_patterns(tmp_path: Path) -> None:
    q = tmp_path / "complex_model.sql"
    q.write_text(
        """
        WITH base AS (
            SELECT
                o.id,
                o.customer_id,
                o.created_at,
                ROW_NUMBER() OVER (PARTITION BY o.customer_id ORDER BY o.created_at DESC) AS rn
            FROM {{ ref('orders') }} o
            LEFT JOIN {{ ref('customers') }} c ON COALESCE(o.customer_id, -1) = COALESCE(c.id, -1)
            WHERE DATE(o.created_at) >= '2025-01-01'
              AND (o.status = 'paid' OR o.amount > 100)
              AND c.tier = 'gold'
              AND o.customer_id NOT IN (SELECT blocked_id FROM {{ ref('blocked') }})
        ),
        deduped AS (
            SELECT id, customer_id FROM base WHERE rn = 1
        )
        SELECT d1.id
        FROM deduped d1
        UNION ALL
        SELECT d2.id
        FROM deduped d2
        """
    )
    report = scan_directory(tmp_path, dialect="bigquery")
    assert report.parsed_files == 1
    pats = set(report.findings[0].patterns)
    assert "repeated_cte_reference" in pats
    assert "row_number_dedup" in pats
    assert "outer_filter_over_window" in pats
    assert "function_wrapped_filter_col" in pats
    assert "or_predicate_in_where" in pats
    assert "coalesce_in_join_on" in pats
    assert "left_join_null_rejected_in_where" in pats
    assert "not_in_subquery" in pats
    assert "union_all" in pats


def test_unused_left_join_respects_unqualified_columns(tmp_path: Path) -> None:
    q = tmp_path / "unqualified.sql"
    q.write_text(
        """
        SELECT o.id, tier
        FROM orders o
        LEFT JOIN customers c ON o.customer_id = c.id
        """
    )
    report = scan_directory(tmp_path, dialect="bigquery")
    pats = set(report.findings[0].patterns)
    assert "potentially_unused_left_join" in pats
    assert "unused_left_join_strict" not in pats
