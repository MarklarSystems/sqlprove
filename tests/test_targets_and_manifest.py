"""Tests for warehouse target cost gating, dbt target/manifest.json ingestion, view unfolding, and `sqlprove audit`."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from sqlprove.audit import audit_dbt_manifest
from sqlprove.cli import main as cli_main
from sqlprove.dbt_manifest import load_dbt_manifest, unfold_upstream_views
from sqlprove.fuzzer import differential_fuzz
from sqlprove.prover import ProofStatus, prove_equivalence
from sqlprove.rewrites import only_recommended, only_verified, verify_rewrites_with_ctes
from sqlprove.schema import ColumnSpec, ForeignKeySpec, Schema, TableSpec
from sqlprove.targets import TargetDecision, WarehouseTarget, evaluate_rule_for_target, normalize_rule_family


def _sample_manifest_dict(
    *,
    feeds_materialized: str = "view",
    feeds_sql: str | None = None,
    unique_test_where: str | None = None,
    unique_test_severity: str = "error",
    adapter_type: str = "snowflake",
) -> dict[str, Any]:
    default_feeds_sql = """
    WITH feed_days AS (
      SELECT DISTINCT service_date, organization_id, feed_id
      FROM analytics_db.stg.stg_gtfs_feeds
    ),
    feed_meta AS (
      SELECT feed_id, MAX(region_id) AS max_region
      FROM analytics_db.stg.stg_orgs
      GROUP BY feed_id
    )
    SELECT fd.service_date, fd.organization_id, fm.max_region
    FROM feed_days fd
    LEFT JOIN feed_meta fm ON fd.feed_id = fm.feed_id
    """
    return {
        "metadata": {"adapter_type": adapter_type, "dbt_schema_version": "https://schemas.getdbt.com/dbt/manifest/v12.json"},
        "sources": {
            "source.proj.raw.stg_gtfs_feeds": {
                "resource_type": "source",
                "name": "stg_gtfs_feeds",
                "identifier": "stg_gtfs_feeds",
                "relation_name": "analytics_db.stg.stg_gtfs_feeds",
                "original_file_path": "models/staging/sources.yml",
                "columns": {
                    "service_date": {"data_type": "DATE"},
                    "organization_id": {"data_type": "INT"},
                    "feed_id": {"data_type": "INT"},
                },
            },
            "source.proj.raw.stg_orgs": {
                "resource_type": "source",
                "name": "stg_orgs",
                "identifier": "stg_orgs",
                "relation_name": "analytics_db.stg.stg_orgs",
                "original_file_path": "models/staging/sources.yml",
                "columns": {
                    "feed_id": {"data_type": "INT"},
                    "region_id": {"data_type": "INT"},
                },
            },
        },
        "nodes": {
            "model.proj.tides_publication_feeds": {
                "resource_type": "model",
                "name": "tides_publication_feeds",
                "alias": "tides_publication_feeds",
                "relation_name": "analytics_db.mart.tides_publication_feeds",
                "original_file_path": "models/mart/tides_publication_feeds.sql",
                "config": {"materialized": feeds_materialized},
                "compiled_code": feeds_sql or default_feeds_sql,
                "depends_on": {"nodes": ["source.proj.raw.stg_gtfs_feeds", "source.proj.raw.stg_orgs"]},
                "columns": {},
            },
            "model.proj.tides_publication_organizations": {
                "resource_type": "model",
                "name": "tides_publication_organizations",
                "alias": "tides_publication_organizations",
                "relation_name": "analytics_db.mart.tides_publication_organizations",
                "original_file_path": "models/mart/tides_publication_organizations.sql",
                "config": {"materialized": "table"},
                "compiled_code": (
                    "SELECT DISTINCT organization_id "
                    "FROM analytics_db.mart.tides_publication_feeds "
                    "WHERE organization_id IS NOT NULL"
                ),
                "depends_on": {"nodes": ["model.proj.tides_publication_feeds"]},
                "columns": {},
            },
            "model.proj.snowplow_events": {
                "resource_type": "model",
                "name": "snowplow_events",
                "alias": "snowplow_events",
                "relation_name": "analytics_db.stg.snowplow_events",
                "original_file_path": "models/stg/snowplow_events.sql",
                "config": {"materialized": "table"},
                "compiled_code": "SELECT event_id, user_id, amount FROM analytics_db.raw.raw_events",
                "depends_on": {"nodes": []},
                "columns": {
                    "event_id": {"data_type": "INT"},
                    "user_id": {"data_type": "INT"},
                    "amount": {"data_type": "INT"},
                },
            },
            "model.proj.snowplow_consent_stats": {
                "resource_type": "model",
                "name": "snowplow_consent_stats",
                "alias": "snowplow_consent_stats",
                "relation_name": "analytics_db.mart.snowplow_consent_stats",
                "original_file_path": "models/mart/snowplow_consent_stats.sql",
                "config": {"materialized": "table"},
                "compiled_code": "SELECT DISTINCT event_id, user_id, amount FROM analytics_db.stg.snowplow_events",
                "depends_on": {"nodes": ["model.proj.snowplow_events"]},
                "columns": {},
            },
            "model.proj.orders": {
                "resource_type": "model",
                "name": "orders",
                "alias": "orders",
                "relation_name": "analytics_db.mart.orders",
                "original_file_path": "models/mart/orders.sql",
                "config": {"materialized": "table"},
                "compiled_code": "SELECT order_id, customer_id FROM analytics_db.raw.raw_orders",
                "depends_on": {"nodes": []},
                "columns": {
                    "order_id": {"data_type": "INT"},
                    "customer_id": {"data_type": "INT"},
                },
            },
            "model.proj.order_items": {
                "resource_type": "model",
                "name": "order_items",
                "alias": "order_items",
                "relation_name": "analytics_db.mart.order_items",
                "original_file_path": "models/mart/order_items.sql",
                "config": {"materialized": "table"},
                "compiled_code": "SELECT item_id, order_id, price FROM analytics_db.raw.raw_items",
                "depends_on": {"nodes": []},
                "columns": {
                    "item_id": {"data_type": "INT"},
                    "order_id": {"data_type": "INT"},
                    "price": {"data_type": "INT"},
                },
            },
            "model.proj.fct_item_totals": {
                "resource_type": "model",
                "name": "fct_item_totals",
                "alias": "fct_item_totals",
                "relation_name": "analytics_db.mart.fct_item_totals",
                "original_file_path": "models/mart/fct_item_totals.sql",
                "config": {"materialized": "table"},
                "compiled_code": (
                    "SELECT oi.item_id, oi.price "
                    "FROM analytics_db.mart.order_items oi "
                    "INNER JOIN analytics_db.mart.orders o ON oi.order_id = o.order_id"
                ),
                "depends_on": {"nodes": ["model.proj.order_items", "model.proj.orders"]},
                "columns": {},
            },
            "model.proj.write_only_tables": {
                "resource_type": "model",
                "name": "write_only_tables",
                "alias": "write_only_tables",
                "relation_name": "analytics_db.mart.write_only_tables",
                "original_file_path": "models/mart/write_only_tables.sql",
                "config": {"materialized": "table"},
                "compiled_code": (
                    "SELECT item_id, price FROM analytics_db.mart.order_items "
                    "WHERE item_id >= 100 OR order_id = 42"
                ),
                "depends_on": {"nodes": ["model.proj.order_items"]},
                "columns": {},
            },
            "model.proj.int_quickbooks_bill": {
                "resource_type": "model",
                "name": "int_quickbooks_bill",
                "alias": "int_quickbooks_bill",
                "relation_name": "analytics_db.int.int_quickbooks_bill",
                "original_file_path": "models/int/int_quickbooks_bill.sql",
                "config": {"materialized": "table"},
                "compiled_code": (
                    "WITH base AS (SELECT item_id, order_id, price FROM analytics_db.mart.order_items WHERE price > 0) "
                    "SELECT item_id, order_id AS acct, 'debit' AS kind FROM base "
                    "UNION ALL "
                    "SELECT item_id, price AS acct, 'credit' AS kind FROM base"
                ),
                "depends_on": {"nodes": ["model.proj.order_items"]},
                "columns": {},
            },
            # dbt generic tests
            "test.proj.not_null_snowplow_events_event_id": {
                "resource_type": "test",
                "attached_node": "model.proj.snowplow_events",
                "column_name": "event_id",
                "config": {"severity": "error"},
                "test_metadata": {"name": "not_null", "kwargs": {"column_name": "event_id"}},
                "depends_on": {"nodes": ["model.proj.snowplow_events"]},
            },
            "test.proj.unique_snowplow_events_event_id": {
                "resource_type": "test",
                "attached_node": "model.proj.snowplow_events",
                "column_name": "event_id",
                "config": {"severity": unique_test_severity, **({"where": unique_test_where} if unique_test_where else {})},
                "test_metadata": {"name": "unique", "kwargs": {"column_name": "event_id"}},
                "depends_on": {"nodes": ["model.proj.snowplow_events"]},
            },
            "test.proj.unique_orders_order_id": {
                "resource_type": "test",
                "attached_node": "model.proj.orders",
                "column_name": "order_id",
                "config": {"severity": "error"},
                "test_metadata": {"name": "unique", "kwargs": {"column_name": "order_id"}},
                "depends_on": {"nodes": ["model.proj.orders"]},
            },
            "test.proj.not_null_order_items_order_id": {
                "resource_type": "test",
                "attached_node": "model.proj.order_items",
                "column_name": "order_id",
                "config": {"severity": "error"},
                "test_metadata": {"name": "not_null", "kwargs": {"column_name": "order_id"}},
                "depends_on": {"nodes": ["model.proj.order_items"]},
            },
            "test.proj.relationships_order_items_order_id": {
                "resource_type": "test",
                "attached_node": "model.proj.order_items",
                "column_name": "order_id",
                "config": {"severity": "error"},
                "test_metadata": {
                    "name": "relationships",
                    "kwargs": {"column_name": "order_id", "to": "ref('orders')", "field": "order_id"},
                },
                "depends_on": {"nodes": ["model.proj.order_items", "model.proj.orders"]},
            },
        },
    }


def test_warehouse_target_policy_matches_live_cloud_benchmarks() -> None:
    assert normalize_rule_family("cte[foo]:eliminate_unused_left_join:dims") == "eliminate_unused_left_join"

    # C07 OR -> UNION ALL: big BigQuery Editions win (-75.6%), neutral on On-Demand, BLOCKED on Snowflake (+16.5% regression!)
    assert evaluate_rule_for_target("split_or_to_disjoint_union_all_null_safe", WarehouseTarget.BIGQUERY_EDITIONS).decision == TargetDecision.RECOMMENDED
    assert evaluate_rule_for_target("split_or_to_disjoint_union_all_null_safe", WarehouseTarget.BIGQUERY_ONDEMAND).decision == TargetDecision.NEUTRAL
    assert evaluate_rule_for_target("split_or_to_disjoint_union_all_null_safe", WarehouseTarget.SNOWFLAKE).decision == TargetDecision.BLOCKED

    # C01 TIDES cross-view collapse: killer on Snowflake (-95.9% time), neutral on BigQuery Editions
    assert evaluate_rule_for_target("collapse_view_dead_left_join_and_nested_distinct", WarehouseTarget.SNOWFLAKE).decision == TargetDecision.RECOMMENDED
    assert evaluate_rule_for_target("collapse_view_dead_left_join_and_nested_distinct", WarehouseTarget.BIGQUERY_EDITIONS).decision == TargetDecision.NEUTRAL

    # C08 EXTRACT -> range: killer on BigQuery (-91.3% billed / -92.5% slots), neutral on Snowflake
    assert evaluate_rule_for_target("rewrite_date_extractor_to_range", WarehouseTarget.BIGQUERY_ONDEMAND).decision == TargetDecision.RECOMMENDED
    assert evaluate_rule_for_target("rewrite_date_extractor_to_range", WarehouseTarget.BIGQUERY_EDITIONS).decision == TargetDecision.RECOMMENDED
    assert evaluate_rule_for_target("rewrite_date_extractor_to_range", WarehouseTarget.SNOWFLAKE).decision == TargetDecision.NEUTRAL

    # C09 2x CTE UNION ALL: killer on BQ Editions (-61.2%) & Snowflake (-70.4%), neutral on BQ On-Demand
    assert evaluate_rule_for_target("collapse_repeated_cte_union_all", WarehouseTarget.BIGQUERY_EDITIONS).decision == TargetDecision.RECOMMENDED
    assert evaluate_rule_for_target("collapse_repeated_cte_union_all", WarehouseTarget.SNOWFLAKE).decision == TargetDecision.RECOMMENDED
    assert evaluate_rule_for_target("collapse_repeated_cte_union_all", WarehouseTarget.BIGQUERY_ONDEMAND).decision == TargetDecision.NEUTRAL


def test_dialect_native_a8_rewrites_prove_algebraically_across_bq_sf_duckdb() -> None:
    schema = Schema(
        tables={
            "bills": TableSpec(
                "bills",
                (
                    ColumnSpec("id", "INT", False),
                    ColumnSpec("acct_a", "INT", True),
                    ColumnSpec("acct_b", "INT", True),
                    ColumnSpec("amt", "INT", True),
                ),
                primary_key=("id",),
            )
        }
    )
    sql = (
        "WITH b AS (SELECT id, acct_a, acct_b, amt FROM bills WHERE amt > 0) "
        "SELECT id, acct_a AS acct, 'debit' AS kind FROM b "
        "UNION ALL "
        "SELECT id, acct_b AS acct, 'credit' AS kind FROM b"
    )
    for dialect, expected_snippet, target in (
        ("bigquery", "UNNEST([0, 1]) AS _branch", WarehouseTarget.BIGQUERY_EDITIONS),
        ("snowflake", "FROM (VALUES (0), (1))", WarehouseTarget.SNOWFLAKE),
        ("duckdb", "VALUES (0), (1)", WarehouseTarget.DUCKDB),
    ):
        cands = verify_rewrites_with_ctes(sql, schema, dialect=dialect, target=target, bound=2)
        verified = only_verified(cands)
        assert len(verified) == 1
        assert verified[0].verification.status == ProofStatus.ALGEBRAICALLY_PROVEN
        assert verified[0].verification.rule_name == "A8_repeated_source_union_all_cross_join"
        assert expected_snippet in verified[0].rewritten_sql
        if target in (WarehouseTarget.BIGQUERY_EDITIONS, WarehouseTarget.SNOWFLAKE):
            assert len(only_recommended(cands)) == 1
        # Verify dialect-native SQL equivalence via DuckDB fuzzing (0 counterexamples)
        if dialect != "bigquery":
            assert differential_fuzz(sql, verified[0].rewritten_sql, schema, trials=40, dialect=dialect) is None


def test_dbt_manifest_audit_unfolds_views_and_gates_per_warehouse(tmp_path: Path) -> None:
    manifest_file = tmp_path / "target" / "manifest.json"
    manifest_file.parent.mkdir(parents=True)
    manifest_file.write_text(json.dumps(_sample_manifest_dict()), encoding="utf-8")

    # 1. Snowflake audit: TIDES view collapse + Snowplow PK DISTINCT + Jaffle FK dead join + QuickBooks CTE recommended;
    #    write_only_tables OR -> UNION ALL must be BLOCKED!
    sf_report = audit_dbt_manifest(tmp_path, target=WarehouseTarget.SNOWFLAKE, bound=2)
    by_model = {f.model_name: f for f in sf_report.findings}

    tides = by_model["tides_publication_organizations"]
    assert tides.unfolded_views == ("tides_publication_feeds",)
    assert len(tides.recommended) == 1
    assert tides.recommended[0].verification.status == ProofStatus.ALGEBRAICALLY_PROVEN
    assert tides.recommended[0].verification.rule_name == "A4_view_dead_left_join_and_nested_distinct"
    assert "stg_gtfs_feeds" in tides.recommended[0].rewritten_sql

    snowplow = by_model["snowplow_consent_stats"]
    assert len(snowplow.recommended) == 1
    assert snowplow.recommended[0].verification.rule_name == "A3b_redundant_distinct_on_non_null_unique_key"

    jaffle = by_model["fct_item_totals"]
    assert len(jaffle.recommended) == 1
    assert jaffle.recommended[0].verification.rule_name == "A2_dead_inner_join_with_fk"

    qb = by_model["int_quickbooks_bill"]
    assert len(qb.recommended) == 1
    assert qb.recommended[0].verification.rule_name == "A8_repeated_source_union_all_cross_join"

    or_model = by_model["write_only_tables"]
    assert len(or_model.recommended) == 0
    assert len(or_model.blocked) >= 1
    assert all(c.target_advice and c.target_advice.decision == TargetDecision.BLOCKED for c in or_model.blocked)

    # 2. BigQuery Editions audit: write_only_tables OR -> UNION ALL is RECOMMENDED; TIDES view is NEUTRAL!
    bq_ed = audit_dbt_manifest(tmp_path, target=WarehouseTarget.BIGQUERY_EDITIONS, bound=2)
    bq_by_model = {f.model_name: f for f in bq_ed.findings}
    assert len(bq_by_model["write_only_tables"].recommended) == 1
    assert bq_by_model["write_only_tables"].recommended[0].verification.status == ProofStatus.ALGEBRAICALLY_PROVEN
    assert len(bq_by_model["tides_publication_organizations"].recommended) == 0
    assert len(bq_by_model["tides_publication_organizations"].neutral) == 1

    # 3. BigQuery On-Demand audit: QuickBooks CTE & OR -> UNION ALL are NEUTRAL (0% billed byte win on On-Demand)
    bq_od = audit_dbt_manifest(tmp_path, target=WarehouseTarget.BIGQUERY_ONDEMAND, bound=2)
    od_by_model = {f.model_name: f for f in bq_od.findings}
    assert len(od_by_model["int_quickbooks_bill"].recommended) == 0
    assert len(od_by_model["int_quickbooks_bill"].neutral) == 1


def test_manifest_soundness_never_unfolds_tables_or_volatile_views_or_filtered_tests(tmp_path: Path) -> None:
    # 1. Materialized TABLE must NEVER be unfolded (Tuva safety rule)
    m_table = tmp_path / "manifest_table.json"
    m_table.write_text(json.dumps(_sample_manifest_dict(feeds_materialized="table")), encoding="utf-8")
    manifest_tbl = load_dbt_manifest(m_table)
    unfolded_tbl = unfold_upstream_views(
        manifest_tbl.models["model.proj.tides_publication_organizations"],
        manifest_tbl,
        dialect="snowflake",
    )
    assert unfolded_tbl.unfolded_views == ()

    # 2. Volatile view (CURRENT_TIMESTAMP) must NEVER be unfolded
    volatile_sql = (
        "SELECT DISTINCT organization_id, CURRENT_TIMESTAMP() AS loaded_at "
        "FROM analytics_db.stg.stg_gtfs_feeds"
    )
    m_vol = tmp_path / "manifest_volatile.json"
    m_vol.write_text(json.dumps(_sample_manifest_dict(feeds_materialized="view", feeds_sql=volatile_sql)), encoding="utf-8")
    manifest_vol = load_dbt_manifest(m_vol)
    unfolded_vol = unfold_upstream_views(
        manifest_vol.models["model.proj.tides_publication_organizations"],
        manifest_vol,
        dialect="snowflake",
    )
    assert unfolded_vol.unfolded_views == ()
    assert unfolded_vol.skipped_views == ("tides_publication_feeds",)

    # 3. Filtered (`where:`) or `severity: warn` unique test MUST NOT unlock dropping DISTINCT!
    for kw in ({"unique_test_where": "amount > 0"}, {"unique_test_severity": "warn"}):
        m_filt = tmp_path / f"manifest_{list(kw.keys())[0]}.json"
        m_filt.write_text(json.dumps(_sample_manifest_dict(**kw)), encoding="utf-8")
        rep = audit_dbt_manifest(m_filt, target=WarehouseTarget.SNOWFLAKE, models={"snowplow_consent_stats"}, bound=2)
        finding = rep.findings[0]
        assert len(finding.recommended) == 0
        assert finding.unsafe_counterexamples >= 1


def test_cli_audit_and_rewrite_with_target_flag(tmp_path: Path, capsys) -> None:
    manifest_file = tmp_path / "target" / "manifest.json"
    manifest_file.parent.mkdir(parents=True)
    manifest_file.write_text(json.dumps(_sample_manifest_dict()), encoding="utf-8")

    # JSON output
    rc = cli_main(["audit", str(tmp_path), "--target", "snowflake", "--format", "json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["target"] == "snowflake"
    assert payload["summary"]["total_recommended"] == 4
    assert payload["summary"]["total_blocked_by_target"] >= 1

    # Markdown output
    rc = cli_main(["audit", str(tmp_path), "--target", "snowflake", "--format", "markdown", "--show-all"])
    assert rc == 0
    md = capsys.readouterr().out
    assert "tides_publication_organizations" in md
    assert "`BLOCKED`" in md

    # `sqlprove rewrite --target snowflake` blocks OR -> UNION ALL
    schema_path = tmp_path / "schema.json"
    schema_path.write_text(
        json.dumps(
            {
                "tables": {
                    "events": {
                        "columns": [
                            {"name": "id", "type": "INT", "nullable": False},
                            {"name": "user_id", "type": "INT", "nullable": True},
                            {"name": "amt", "type": "INT", "nullable": True},
                        ],
                        "primary_key": ["id"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    rc = cli_main(
        [
            "rewrite",
            "--sql",
            "SELECT id, amt FROM events WHERE id >= 100 OR user_id = 42",
            "--schema",
            str(schema_path),
            "--target",
            "snowflake",
        ]
    )
    assert rc == 0
    rew_out = json.loads(capsys.readouterr().out)
    assert rew_out["verified"] >= 1
    assert rew_out["recommended"] == 0
    assert any(r["target_decision"] == "BLOCKED" for r in rew_out["rewrites"])


def test_qualified_compiled_sql_fuzz_and_counterexample_confirmation() -> None:
    schema = Schema(
        tables={
            "order_items": TableSpec(
                "order_items",
                (
                    ColumnSpec("item_id", "INT", False),
                    ColumnSpec("order_id", "INT", False),
                    ColumnSpec("price", "INT", True),
                ),
                primary_key=("item_id",),
                foreign_keys=(ForeignKeySpec(("order_id",), "orders", ("order_id",)),),
            ),
            "orders": TableSpec(
                "orders",
                (ColumnSpec("order_id", "INT", False),),
                primary_key=("order_id",),
            ),
        }
    )
    q1 = "SELECT oi.item_id, oi.price FROM analytics_db.mart.order_items oi INNER JOIN analytics_db.mart.orders o ON oi.order_id = o.order_id"
    q2 = "SELECT oi.item_id, oi.price FROM analytics_db.mart.order_items oi"
    ver = prove_equivalence(q1, q2, schema, dialect="snowflake", bound=2)
    assert ver.status == ProofStatus.ALGEBRAICALLY_PROVEN
    assert differential_fuzz(q1, q2, schema, trials=80, dialect="snowflake") is None

    # Counterexample confirmation in DuckDB on qualified table names when FK is missing
    schema_no_fk = Schema(
        tables={
            "order_items": TableSpec(
                "order_items",
                (
                    ColumnSpec("item_id", "INT", False),
                    ColumnSpec("order_id", "INT", True),
                    ColumnSpec("price", "INT", True),
                ),
                primary_key=("item_id",),
            ),
            "orders": TableSpec(
                "orders",
                (ColumnSpec("order_id", "INT", False),),
                primary_key=("order_id",),
            ),
        }
    )
    ver_ce = prove_equivalence(q1, q2, schema_no_fk, dialect="snowflake", bound=2)
    assert ver_ce.status == ProofStatus.COUNTEREXAMPLE_FOUND
    assert ver_ce.duckdb_confirmed is True
