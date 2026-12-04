"""Tests for v0.3.0: per-model table_stats.json / dbt meta: cost calibration and --skip-if-clean PR anti-spam."""

from __future__ import annotations

import json
from pathlib import Path

from sqlprove.audit import audit_dbt_manifest
from sqlprove.cli import main as cli_main
from sqlprove.targets import WarehouseTarget


def _manifest_with_meta() -> dict:
    return {
        "metadata": {"adapter_type": "bigquery"},
        "sources": {
            "source.p.raw.events": {
                "resource_type": "source",
                "name": "events",
                "identifier": "events",
                "relation_name": "proj.raw.events",
                "original_file_path": "models/sources.yml",
                "columns": {
                    "event_id": {"data_type": "INT"},
                    "created_at": {"data_type": "TIMESTAMP"},
                    "is_default": {"data_type": "BOOL"},
                    "amount": {"data_type": "INT"},
                },
            }
        },
        "nodes": {
            "model.p.fct_dec_events": {
                "resource_type": "model",
                "name": "fct_dec_events",
                "alias": "fct_dec_events",
                "relation_name": "proj.mart.fct_dec_events",
                "original_file_path": "models/mart/fct_dec_events.sql",
                "config": {"materialized": "table"},
                "meta": {"table_gb": 1024, "runs_per_month": 30},
                "compiled_code": (
                    "SELECT event_id, amount FROM proj.raw.events "
                    "WHERE EXTRACT(YEAR FROM created_at) = 2025 AND EXTRACT(MONTH FROM created_at) = 12"
                ),
                "depends_on": {"nodes": ["source.p.raw.events"]},
                "columns": {},
            },
            "model.p.fct_default_events": {
                "resource_type": "model",
                "name": "fct_default_events",
                "alias": "fct_default_events",
                "relation_name": "proj.mart.fct_default_events",
                "original_file_path": "models/mart/fct_default_events.sql",
                "config": {"materialized": "table"},
                "meta": {},
                "compiled_code": (
                    "SELECT event_id, amount FROM proj.raw.events WHERE COALESCE(is_default, FALSE)"
                ),
                "depends_on": {"nodes": ["source.p.raw.events"]},
                "columns": {},
            },
            "model.p.clean_model": {
                "resource_type": "model",
                "name": "clean_model",
                "alias": "clean_model",
                "relation_name": "proj.mart.clean_model",
                "original_file_path": "models/mart/clean_model.sql",
                "config": {"materialized": "table"},
                "compiled_code": "SELECT event_id, amount FROM proj.raw.events WHERE amount > 10",
                "depends_on": {"nodes": ["source.p.raw.events"]},
                "columns": {},
            },
        },
    }


def test_per_model_dbt_meta_and_table_stats_precedence(tmp_path: Path) -> None:
    mpath = tmp_path / "target" / "manifest.json"
    mpath.parent.mkdir(parents=True)
    mpath.write_text(json.dumps(_manifest_with_meta()), encoding="utf-8")

    # 1. dbt meta: calibrates fct_dec_events ONLY; fct_default_events has no meta -> None (never fabricated!)
    rep_meta = audit_dbt_manifest(tmp_path, target=WarehouseTarget.BIGQUERY_ONDEMAND, bound=2)
    d_meta = rep_meta.to_dict()
    by_name = {f["model_name"]: f for f in d_meta["findings"]}
    # 1024 GB x 30 runs x 91.3% x $6.25/TB = $171.19
    assert by_name["fct_dec_events"]["recommended"][0]["estimated_monthly_usd"] == 171.19
    assert by_name["fct_default_events"]["recommended"][0]["estimated_monthly_usd"] is None
    assert d_meta["summary"]["estimated_monthly_usd_total"] == 171.19

    # 2. table_stats.json overrides dbt meta: on fct_dec_events AND supplies stats for fct_default_events
    stats_file = tmp_path / "table_stats.json"
    stats_file.write_text(
        json.dumps(
            {
                "cost_per_tb": 5.0,
                "models": {
                    "fct_dec_events": {"table_gb": 2048, "runs_per_month": 30},
                    "fct_default_events": {"table_gb": 512, "runs_per_month": 60},
                },
            }
        ),
        encoding="utf-8",
    )
    rep_stats = audit_dbt_manifest(
        tmp_path,
        target=WarehouseTarget.BIGQUERY_ONDEMAND,
        table_stats_path=stats_file,
        bound=2,
    )
    d_stats = rep_stats.to_dict()
    by_name_s = {f["model_name"]: f for f in d_stats["findings"]}
    # fct_dec_events: 2 TB x 30 x 91.3% x $5.00 = $273.90
    assert by_name_s["fct_dec_events"]["recommended"][0]["estimated_monthly_usd"] == 273.90
    # fct_default_events: 0.5 TB x 60 x 87.1% x $5.00 = $130.65
    assert by_name_s["fct_default_events"]["recommended"][0]["estimated_monthly_usd"] == 130.65
    assert d_stats["summary"]["estimated_monthly_usd_total"] == 404.55


def test_cli_skip_if_clean_prevents_pr_comment_spam(tmp_path: Path, capsys) -> None:
    mpath = tmp_path / "target" / "manifest.json"
    mpath.parent.mkdir(parents=True)
    mpath.write_text(json.dumps(_manifest_with_meta()), encoding="utf-8")

    # Auditing ONLY clean_model with --skip-if-clean must produce ZERO stdout (so GH Action posts no comment)
    rc = cli_main(
        [
            "audit",
            str(tmp_path),
            "--models",
            "clean_model",
            "--target",
            "bigquery-ondemand",
            "--format",
            "github-pr",
            "--skip-if-clean",
        ]
    )
    assert rc == 0
    assert capsys.readouterr().out == ""

    # Auditing fct_dec_events with --skip-if-clean emits the full PR comment with dbt meta: $/mo estimate
    rc = cli_main(
        [
            "audit",
            str(tmp_path),
            "--models",
            "fct_dec_events",
            "--target",
            "bigquery-ondemand",
            "--format",
            "github-pr",
            "--skip-if-clean",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "fct_dec_events" in out
    assert "$171.19/mo" in out
    assert "<details>" in out


def test_flat_table_stats_json_format_via_cli(tmp_path: Path, capsys) -> None:
    mpath = tmp_path / "target" / "manifest.json"
    mpath.parent.mkdir(parents=True)
    mpath.write_text(json.dumps(_manifest_with_meta()), encoding="utf-8")

    flat_stats = tmp_path / "flat_stats.json"
    flat_stats.write_text(
        json.dumps({"fct_default_events": {"table_gb": 1024, "runs_per_month": 30}}),
        encoding="utf-8",
    )
    rc = cli_main(
        [
            "audit",
            str(tmp_path),
            "--models",
            "fct_default_events",
            "--target",
            "bigquery-ondemand",
            "--table-stats",
            str(flat_stats),
            "--format",
            "json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    # 1 TB x 30 x 87.1% x $6.25 = $163.31
    assert payload["summary"]["estimated_monthly_usd_total"] == 163.31
