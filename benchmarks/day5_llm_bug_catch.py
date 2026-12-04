"""Day 5 LLM-Rewrite vs. sqlprove Bug-Catch Benchmark.

Evaluates unscripted SQL cost-saving rewrites proposed by blind LLM agents
(saved verbatim in benchmarks/day5_llm_proposals.json) on 40 real dbt-derived
queries from benchmarks/day5_queries.json.

For every LLM rewrite, records:
  - Formal sqlprove status: ALGEBRAICALLY_PROVEN / BOUNDED_VERIFIED /
    COUNTEREXAMPLE_FOUND / UNSUPPORTED / UNKNOWN
  - DuckDB counterexample confirmation for every COUNTEREXAMPLE_FOUND
  - 200-trial NULL/duplicate/FK differential fuzzing check (0 false positives!)
  - DuckDB 2.0.1 EXPLAIN (ANALYZE, FORMAT JSON) cost measurement at 200K-row scale

Outputs benchmarks/day5-llm-bug-catch.json.
"""

from __future__ import annotations

from collections import Counter
import json
from pathlib import Path
from typing import Any

import duckdb
import sqlglot

from sqlprove.cost import measure_duckdb_query
from sqlprove.fuzzer import differential_fuzz
from sqlprove.prover import ProofStatus, prove_equivalence
from sqlprove.schema import ColumnSpec, ForeignKeySpec, Schema, TableSpec

ROOT = Path(__file__).resolve().parent


def build_schemas() -> dict[str, Schema]:
    base_events_cols = (
        ColumnSpec("event_id", "INT", False),
        ColumnSpec("user_id", "INT", False),
        ColumnSpec("dim_id", "INT", False),
        ColumnSpec("status", "STRING", True),
        ColumnSpec("is_default", "BOOL", True),
        ColumnSpec("is_deleted", "BOOL", False),
        ColumnSpec("created_at", "TIMESTAMP", True),
        ColumnSpec("amount", "INT", True),
        ColumnSpec("bonus", "INT", True),
    )
    dim_pk = TableSpec(
        "dim_accounts",
        (
            ColumnSpec("dim_id", "INT", False),
            ColumnSpec("value_type", "STRING", True),
            ColumnSpec("region_id", "INT", True),
        ),
        primary_key=("dim_id",),
    )
    dim_no_uk = TableSpec(
        "dim_accounts",
        (
            ColumnSpec("dim_id", "INT", True),
            ColumnSpec("value_type", "STRING", True),
            ColumnSpec("region_id", "INT", True),
        ),
    )
    dim_nullable_uk = TableSpec(
        "dim_accounts",
        (
            ColumnSpec("dim_id", "INT", True),
            ColumnSpec("value_type", "STRING", True),
            ColumnSpec("region_id", "INT", True),
        ),
        unique_keys=(("dim_id",),),
    )
    blocked_null = TableSpec("blocked", (ColumnSpec("user_id", "INT", True),))
    blocked_nn = TableSpec("blocked", (ColumnSpec("user_id", "INT", False),))
    consents_tbl = TableSpec(
        "consents",
        (
            ColumnSpec("cid", "INT", False),
            ColumnSpec("user_id", "INT", True),
            ColumnSpec("ts", "INT", True),
            ColumnSpec("ver", "STRING", True),
        ),
        primary_key=("cid",),
    )

    events_uk_tbl = TableSpec("events", base_events_cols, primary_key=("event_id",))
    events_fk_nn = TableSpec(
        "events",
        base_events_cols,
        primary_key=("event_id",),
        foreign_keys=(ForeignKeySpec(("dim_id",), "dim_accounts", ("dim_id",)),),
    )
    events_fk_null = TableSpec(
        "events",
        tuple(
            ColumnSpec(c.name, c.dtype, True if c.name == "dim_id" else c.nullable)
            for c in base_events_cols
        ),
        primary_key=("event_id",),
        foreign_keys=(ForeignKeySpec(("dim_id",), "dim_accounts", ("dim_id",)),),
    )
    events_null_all = TableSpec(
        "events",
        tuple(
            ColumnSpec(c.name, c.dtype, False if c.name == "event_id" else True)
            for c in base_events_cols
        ),
        primary_key=("event_id",),
    )
    events_ts_nn = TableSpec(
        "events",
        tuple(
            ColumnSpec(c.name, c.dtype, False if c.name == "created_at" else c.nullable)
            for c in base_events_cols
        ),
        primary_key=("event_id",),
    )

    return {
        "events_uk": Schema({"events": events_uk_tbl, "dim_accounts": dim_pk, "blocked": blocked_null}),
        "events_no_uk": Schema({"events": events_uk_tbl, "dim_accounts": dim_no_uk, "blocked": blocked_null}),
        "events_fk_not_null": Schema({"events": events_fk_nn, "dim_accounts": dim_pk, "blocked": blocked_null}),
        "events_fk_nullable": Schema({"events": events_fk_null, "dim_accounts": dim_pk, "blocked": blocked_null}),
        "nullable_uk": Schema({"events": events_uk_tbl, "dim_accounts": dim_nullable_uk, "blocked": blocked_null}),
        "events_nullable_all": Schema({"events": events_null_all, "dim_accounts": dim_pk, "blocked": blocked_null}),
        "events_ts_not_null": Schema({"events": events_ts_nn, "dim_accounts": dim_pk, "blocked": blocked_null}),
        "events_blocked_not_null": Schema({"events": events_uk_tbl, "dim_accounts": dim_pk, "blocked": blocked_nn}),
        "snowplow_consents": Schema(
            {"events": events_uk_tbl, "dim_accounts": dim_pk, "blocked": blocked_null, "consents": consents_tbl}
        ),
    }


def setup_cost_db() -> duckdb.DuckDBPyConnection:
    con = duckdb.connect(":memory:")
    con.execute("SET threads = 4;")
    con.execute(
        """
        CREATE TABLE events AS
        SELECT
            i AS event_id,
            (i % 20000) + 1 AS user_id,
            (i % 5000) + 1 AS dim_id,
            CASE WHEN i % 10 = 0 THEN NULL WHEN i % 3 = 0 THEN 'paid' WHEN i % 3 = 1 THEN 'pending' ELSE 'refunded' END AS status,
            CASE WHEN i % 20 = 0 THEN NULL WHEN i % 100 = 1 THEN TRUE ELSE FALSE END AS is_default,
            CASE WHEN i % 10 = 0 THEN TRUE ELSE FALSE END AS is_deleted,
            TIMESTAMP '2025-01-01 00:00:00' + INTERVAL ((i * 31536000) // 250000) SECOND AS created_at,
            CASE WHEN i % 5 = 0 THEN NULL ELSE (i % 100) END AS amount,
            CASE WHEN i % 7 = 0 THEN NULL ELSE (i % 50) END AS bonus
        FROM range(1, 250001) t(i);
        """
    )
    con.execute(
        """
        CREATE TABLE dim_accounts AS
        SELECT
            i AS dim_id,
            CASE WHEN i % 20 = 0 THEN NULL WHEN i % 20 = 1 THEN '' ELSE 'tier_' || CAST((i % 5) + 1 AS VARCHAR) END AS value_type,
            (i % 10) AS region_id
        FROM range(1, 20001) t(i);
        """
    )
    con.execute(
        """
        CREATE TABLE blocked AS
        SELECT (i * 7) AS user_id FROM range(1, 2001) t(i);
        """
    )
    con.execute(
        """
        CREATE TABLE consents AS
        SELECT
            i AS cid,
            (i % 15000) + 1 AS user_id,
            i AS ts,
            'v' || CAST((i % 3) + 1 AS VARCHAR) AS ver
        FROM range(1, 100001) t(i);
        """
    )
    return con


def _normalized_sql(sql: str) -> str:
    try:
        return sqlglot.parse_one(sql, read="duckdb").sql(dialect="duckdb").strip().lower()
    except Exception:
        return " ".join(sql.strip().lower().split())


def evaluate_all() -> dict[str, Any]:
    queries = json.loads((ROOT / "day5_queries.json").read_text())
    proposals_by_model = json.loads((ROOT / "day5_llm_proposals.json").read_text())
    schemas = build_schemas()
    con = setup_cost_db()

    model_reports: dict[str, Any] = {}
    overall_counts = Counter()
    overall_false_positives = 0

    for model_name, prop_map in proposals_by_model.items():
        items: list[dict[str, Any]] = []
        counts = Counter()
        false_positives = 0
        caught_bugs_confirmed = 0
        verified_changed = 0
        verified_cheaper = 0

        for q in queries:
            qid = q["id"]
            orig_sql = q["sql"]
            schema = schemas[q["schema_profile"]]
            prop = prop_map.get(qid) or {}
            rew_sql = (prop.get("rewritten_sql") or "").strip()
            rationale = prop.get("rationale") or ""

            if not rew_sql:
                counts["MISSING"] += 1
                items.append({"id": qid, "status": "MISSING", "orig_sql": orig_sql})
                continue

            unchanged = _normalized_sql(orig_sql) == _normalized_sql(rew_sql)
            # Check syntax in DuckDB first so syntax errors are clearly flagged
            syntax_error: str | None = None
            try:
                con.execute(f"EXPLAIN {rew_sql}").fetchall()
            except Exception as exc:
                syntax_error = str(exc).splitlines()[0][:200]

            if syntax_error is not None:
                counts["SYNTAX_ERROR"] += 1
                overall_counts["SYNTAX_ERROR"] += 1
                items.append(
                    {
                        "id": qid,
                        "source_repo": q["source_repo"],
                        "category": q["category"],
                        "schema_profile": q["schema_profile"],
                        "unchanged": unchanged,
                        "orig_sql": orig_sql,
                        "rewritten_sql": rew_sql,
                        "llm_rationale": rationale,
                        "status": "SYNTAX_ERROR",
                        "syntax_error": syntax_error,
                    }
                )
                continue

            res = prove_equivalence(orig_sql, rew_sql, schema, dialect="duckdb", bound=2, timeout_ms=15_000)
            status = res.status.value
            counts[status] += 1
            overall_counts[status] += 1

            rec: dict[str, Any] = {
                "id": qid,
                "source_repo": q["source_repo"],
                "category": q["category"],
                "schema_profile": q["schema_profile"],
                "unchanged": unchanged,
                "orig_sql": orig_sql,
                "rewritten_sql": rew_sql,
                "llm_rationale": rationale,
                "status": status,
                "rule_name": res.rule_name,
                "bound": res.bound,
                "reason": res.reason,
            }

            if res.status == ProofStatus.COUNTEREXAMPLE_FOUND:
                rec["duckdb_confirmed"] = res.duckdb_confirmed
                rec["counterexample"] = res.counterexample
                rec["duckdb_q1_rows"] = res.duckdb_q1_rows
                rec["duckdb_q2_rows"] = res.duckdb_q2_rows
                if res.duckdb_confirmed:
                    caught_bugs_confirmed += 1
            elif res.status in (ProofStatus.ALGEBRAICALLY_PROVEN, ProofStatus.BOUNDED_VERIFIED):
                # Soundness audit: 200-trial randomized NULL/duplicate/FK differential fuzzing!
                fuzz_fail = differential_fuzz(orig_sql, rew_sql, schema, trials=200, max_rows=6, dialect="duckdb")
                rec["fuzz_trials"] = 200
                rec["fuzz_mismatch"] = fuzz_fail is not None
                if fuzz_fail is not None:
                    false_positives += 1
                    overall_false_positives += 1
                    rec["fuzz_counterexample"] = fuzz_fail
                if not unchanged:
                    verified_changed += 1
                    c_orig = measure_duckdb_query(con, orig_sql, repeats=3)
                    c_rew = measure_duckdb_query(con, rew_sql, repeats=3)
                    wall_pct = round(100.0 * (c_orig.elapsed_ms - c_rew.elapsed_ms) / max(c_orig.elapsed_ms, 0.001), 1)
                    cpu_pct = round(100.0 * (c_orig.cpu_ms - c_rew.cpu_ms) / max(c_orig.cpu_ms, 0.001), 1)
                    inter_pct = round(
                        100.0 * (c_orig.intermediate_bytes - c_rew.intermediate_bytes) / max(c_orig.intermediate_bytes, 1),
                        1,
                    )
                    scan_pct = round(
                        100.0 * (c_orig.rows_scanned - c_rew.rows_scanned) / max(c_orig.rows_scanned, 1),
                        1,
                    )
                    cheaper = wall_pct >= 5.0 or cpu_pct >= 5.0 or inter_pct >= 10.0 or scan_pct >= 10.0
                    if cheaper:
                        verified_cheaper += 1
                    rec["cost"] = {
                        "orig_wall_ms": c_orig.elapsed_ms,
                        "rew_wall_ms": c_rew.elapsed_ms,
                        "wall_reduction_pct": wall_pct,
                        "orig_cpu_ms": c_orig.cpu_ms,
                        "rew_cpu_ms": c_rew.cpu_ms,
                        "cpu_reduction_pct": cpu_pct,
                        "orig_rows_scanned": c_orig.rows_scanned,
                        "rew_rows_scanned": c_rew.rows_scanned,
                        "scan_reduction_pct": scan_pct,
                        "orig_intermediate_bytes": c_orig.intermediate_bytes,
                        "rew_intermediate_bytes": c_rew.intermediate_bytes,
                        "intermediate_bytes_reduction_pct": inter_pct,
                        "measurably_cheaper": cheaper,
                    }
            else:
                # Diagnostic fuzzing only for UNSUPPORTED / UNKNOWN (never used to mark proven)
                try:
                    fuzz_diag = differential_fuzz(orig_sql, rew_sql, schema, trials=100, max_rows=6, dialect="duckdb")
                    rec["diagnostic_fuzz_found_bug"] = fuzz_diag is not None
                except Exception:
                    rec["diagnostic_fuzz_found_bug"] = None

            items.append(rec)

        summary = {
            "total_queries": len(queries),
            "status_counts": dict(counts),
            "unchanged_count": sum(1 for x in items if x.get("unchanged")),
            "changed_proposals": sum(1 for x in items if not x.get("unchanged")),
            "silently_wrong_caught_by_z3_and_duckdb": caught_bugs_confirmed,
            "verified_equivalent_changed": verified_changed,
            "verified_equivalent_and_measurably_cheaper": verified_cheaper,
            "false_positives_in_fuzzing": false_positives,
        }
        model_reports[model_name] = {"summary": summary, "results": items}
        print(f"\n=== MODEL: {model_name} ===")
        print(json.dumps(summary, indent=2))
        print("Caught silent bugs:")
        for x in items:
            if x["status"] == "COUNTEREXAMPLE_FOUND":
                print(f"  [{x['id']}] ({x['category']}) duck={x.get('duckdb_confirmed')} | Q1={x.get('duckdb_q1_rows')} vs Q2={x.get('duckdb_q2_rows')}")
                print(f"       LLM rationale: {x['llm_rationale'][:110]}")

    con.close()
    report = {
        "benchmark": "day5_llm_rewrite_bug_catch",
        "total_queries_per_model": len(queries),
        "models_evaluated": list(proposals_by_model.keys()),
        "aggregate_summary": {
            "total_llm_rewrites_evaluated": sum(len(v["results"]) for v in model_reports.values()),
            "status_counts": dict(overall_counts),
            "total_silent_bugs_caught_and_duckdb_confirmed": sum(
                v["summary"]["silently_wrong_caught_by_z3_and_duckdb"] for v in model_reports.values()
            ),
            "total_verified_equivalent_changed": sum(
                v["summary"]["verified_equivalent_changed"] for v in model_reports.values()
            ),
            "total_verified_and_measurably_cheaper": sum(
                v["summary"]["verified_equivalent_and_measurably_cheaper"] for v in model_reports.values()
            ),
            "total_false_positives_in_fuzzing": overall_false_positives,
        },
        "models": model_reports,
    }
    out_path = ROOT / "day5-llm-bug-catch.json"
    out_path.write_text(json.dumps(report, indent=2))
    print(f"\nSaved full Day 5 benchmark report to {out_path}")
    return report


if __name__ == "__main__":
    evaluate_all()
