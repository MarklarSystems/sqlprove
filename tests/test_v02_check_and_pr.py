"""Tests for v0.2.0 additions: zero-config `sqlprove check`, `--format github-pr`, and parameterized $/mo estimator."""

from __future__ import annotations

import json
from pathlib import Path

from sqlprove.audit import audit_dbt_manifest
from sqlprove.cli import main as cli_main
from sqlprove.targets import CostParams, WarehouseTarget, estimate_monthly_savings, evaluate_rule_for_target


def _pr_manifest() -> dict:
    return {
        "metadata": {"adapter_type": "snowflake"},
        "sources": {
            "source.p.raw.gtfs": {
                "resource_type": "source",
                "name": "gtfs",
                "identifier": "gtfs",
                "relation_name": "db.stg.gtfs",
                "original_file_path": "models/sources.yml",
                "columns": {"service_date": {"data_type": "DATE"}, "org_id": {"data_type": "INT"}, "feed_id": {"data_type": "INT"}},
            },
            "source.p.raw.orgs": {
                "resource_type": "source",
                "name": "orgs",
                "identifier": "orgs",
                "relation_name": "db.stg.orgs",
                "original_file_path": "models/sources.yml",
                "columns": {"feed_id": {"data_type": "INT"}, "region_id": {"data_type": "INT"}},
            },
        },
        "nodes": {
            "model.p.v_feeds": {
                "resource_type": "model",
                "name": "v_feeds",
                "alias": "v_feeds",
                "relation_name": "db.mart.v_feeds",
                "original_file_path": "models/mart/v_feeds.sql",
                "config": {"materialized": "view"},
                "compiled_code": (
                    "WITH fd AS (SELECT DISTINCT service_date, org_id, feed_id FROM db.stg.gtfs), "
                    "fm AS (SELECT feed_id, MAX(region_id) AS max_r FROM db.stg.orgs GROUP BY feed_id) "
                    "SELECT fd.service_date, fd.org_id, fm.max_r FROM fd LEFT JOIN fm ON fd.feed_id = fm.feed_id"
                ),
                "depends_on": {"nodes": ["source.p.raw.gtfs", "source.p.raw.orgs"]},
                "columns": {},
            },
            "model.p.mart_orgs": {
                "resource_type": "model",
                "name": "mart_orgs",
                "alias": "mart_orgs",
                "relation_name": "db.mart.mart_orgs",
                "original_file_path": "models/mart/mart_orgs.sql",
                "config": {"materialized": "table"},
                "compiled_code": "SELECT DISTINCT org_id FROM db.mart.v_feeds WHERE org_id IS NOT NULL",
                "depends_on": {"nodes": ["model.p.v_feeds"]},
                "columns": {},
            },
            "model.p.or_query": {
                "resource_type": "model",
                "name": "or_query",
                "alias": "or_query",
                "relation_name": "db.mart.or_query",
                "original_file_path": "models/mart/or_query.sql",
                "config": {"materialized": "table"},
                "compiled_code": "SELECT feed_id, org_id FROM db.stg.gtfs WHERE feed_id >= 100 OR org_id = 42",
                "depends_on": {"nodes": ["source.p.raw.gtfs"]},
                "columns": {},
            },
        },
    }


def test_parameterized_cost_estimator_math_and_fail_closed_guards() -> None:
    # BigQuery On-Demand: 1024 GB (1 TB) x 30 runs/mo x 91.3% reduction x $6.25/TB = $171.19/mo
    adv_bq = evaluate_rule_for_target("rewrite_date_extractor_to_range", WarehouseTarget.BIGQUERY_ONDEMAND)
    assert estimate_monthly_savings(adv_bq, None) is None
    assert estimate_monthly_savings(adv_bq, CostParams(table_gb=None, runs_per_month=30)) is None

    est_bq = estimate_monthly_savings(adv_bq, CostParams(table_gb=1024.0, runs_per_month=30, cost_per_tb=6.25))
    assert est_bq is not None
    assert est_bq.monthly_usd_saved == 171.19
    assert "1024 GB/run" in est_bq.basis

    # Snowflake: 60s/run on M (4 cr/hr) x 60 runs/mo x 95.9% reduction x $3.00/cr = $11.51/mo
    adv_sf = evaluate_rule_for_target("collapse_view_dead_left_join_and_nested_distinct", WarehouseTarget.SNOWFLAKE)
    est_sf = estimate_monthly_savings(
        adv_sf,
        CostParams(avg_runtime_sec=60.0, warehouse_size="M", runs_per_month=60, credit_price=3.0),
    )
    assert est_sf is not None
    assert est_sf.monthly_usd_saved == 11.51

    # BLOCKED rule on Snowflake must NEVER emit positive savings estimate
    adv_blk = evaluate_rule_for_target("split_or_to_disjoint_union_all_null_safe", WarehouseTarget.SNOWFLAKE)
    assert estimate_monthly_savings(
        adv_blk,
        CostParams(avg_runtime_sec=60.0, warehouse_size="M", runs_per_month=60, credit_price=3.0),
    ) is None


def test_cli_check_zero_config_safety_and_unlock_with_inline_constraints(capsys) -> None:
    # 1. Zero-config EXTRACT -> range on BigQuery On-Demand with parameterized $/mo
    rc = cli_main(
        [
            "check",
            "SELECT event_id, amount FROM events WHERE EXTRACT(YEAR FROM created_at) = 2025 AND EXTRACT(MONTH FROM created_at) = 12",
            "--target",
            "bigquery-ondemand",
            "--table-gb",
            "512",
            "--runs-per-month",
            "30",
            "--format",
            "json",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["recommended"] == 1
    assert out["rewrites"][0]["status"] == "ALGEBRAICALLY_PROVEN"
    assert out["rewrites"][0]["estimated_monthly_usd"] == 85.59

    # 2. Zero-config dead LEFT JOIN WITHOUT --unique -> BLOCKED with DuckDB-confirmed counterexample!
    sql_lj = "SELECT o.id, o.amount FROM orders o LEFT JOIN customers c ON o.customer_id = c.id"
    rc = cli_main(["check", sql_lj, "--target", "snowflake"])
    assert rc == 0
    txt_no_uk = capsys.readouterr().out
    assert "COUNTEREXAMPLE_FOUND" in txt_no_uk
    assert "confirmed=True" in txt_no_uk
    assert "--unique <table>.<col>" in txt_no_uk

    # 3. Same query WITH --unique customers.id -> ALGEBRAICALLY_PROVEN + RECOMMENDED!
    rc = cli_main(["check", sql_lj, "--target", "snowflake", "--unique", "customers.id", "--format", "json"])
    assert rc == 0
    out_uk = json.loads(capsys.readouterr().out)
    assert out_uk["recommended"] == 1
    assert out_uk["rewrites"][0]["status"] == "ALGEBRAICALLY_PROVEN"

    # 4. Zero-config dead INNER JOIN unlocked only with --not-null + --fk + --unique
    sql_ij = "SELECT oi.item_id, oi.price FROM order_items oi INNER JOIN orders o ON oi.order_id = o.order_id"
    rc = cli_main(
        [
            "check",
            sql_ij,
            "--target",
            "snowflake",
            "--not-null",
            "order_items.order_id",
            "--fk",
            "order_items.order_id=orders.order_id",
            "--unique",
            "orders.order_id",
            "--format",
            "json",
        ]
    )
    assert rc == 0
    out_fk = json.loads(capsys.readouterr().out)
    assert out_fk["recommended"] == 1
    assert out_fk["rewrites"][0]["rule_name"] == "A2_dead_inner_join_with_fk"

    # 5. OR -> UNION ALL is verified equivalent but BLOCKED on --target snowflake
    rc = cli_main(
        [
            "check",
            "SELECT event_id, amount FROM events WHERE event_id >= 100 OR user_id = 42",
            "--target",
            "snowflake",
        ]
    )
    assert rc == 0
    txt_sf_or = capsys.readouterr().out
    assert "BLOCKED" in txt_sf_or
    assert "REGRESSION" in txt_sf_or


def test_audit_github_pr_format_with_and_without_cost_params(tmp_path: Path, capsys) -> None:
    manifest_file = tmp_path / "target" / "manifest.json"
    manifest_file.parent.mkdir(parents=True)
    manifest_file.write_text(json.dumps(_pr_manifest()), encoding="utf-8")

    # Without --avg-runtime-sec: must NOT fabricate any $/mo figure, must include collapsible <details> + proof badges
    rc = cli_main(["audit", str(tmp_path), "--target", "snowflake", "--format", "github-pr", "--show-all"])
    assert rc == 0
    pr_no_usd = capsys.readouterr().out
    assert "<details><summary>View verified SQL diff" in pr_no_usd
    assert "`ALGEBRAICALLY_PROVEN`" in pr_no_usd
    assert "⛔ **BLOCKED (regression on target)**" in pr_no_usd
    assert "Parameterized Est. Savings" not in pr_no_usd
    assert "Pass `--avg-runtime-sec" in pr_no_usd

    # With --avg-runtime-sec 60 --warehouse-size M --runs-per-month 30: emits explicit parameterized $/mo
    rc = cli_main(
        [
            "audit",
            str(tmp_path),
            "--target",
            "snowflake",
            "--format",
            "github-pr",
            "--avg-runtime-sec",
            "60",
            "--warehouse-size",
            "M",
            "--runs-per-month",
            "30",
        ]
    )
    assert rc == 0
    pr_with_usd = capsys.readouterr().out
    assert "Parameterized Est. Savings" in pr_with_usd
    assert "illustrative" in pr_with_usd
    assert "**Before (Original compiled SQL):**" in pr_with_usd
    assert "**After (Formally verified rewrite):**" in pr_with_usd

    # Direct API sanity check
    rep = audit_dbt_manifest(tmp_path, target=WarehouseTarget.SNOWFLAKE, bound=2)
    d = rep.to_dict(cost_params=CostParams(avg_runtime_sec=60.0, warehouse_size="M", runs_per_month=30))
    assert d["summary"]["estimated_monthly_usd_total"] is not None
    assert d["summary"]["estimated_monthly_usd_total"] > 0
