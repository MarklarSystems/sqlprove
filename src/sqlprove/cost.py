"""Cost & execution measurement hooks (DuckDB 2.0 native JSON profiler + BigQuery dry-run interface)."""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any

import duckdb
import sqlglot


@dataclass(frozen=True)
class CostMeasurement:
    engine: str
    elapsed_ms: float
    row_count: int
    plan_text: str
    cpu_ms: float = 0.0
    rows_scanned: int = 0
    row_groups_scanned: int = 0
    bytes_read: int = 0
    intermediate_bytes: int = 0


def measure_duckdb_query(
    con: duckdb.DuckDBPyConnection,
    sql: str,
    *,
    dialect: str = "duckdb",
    repeats: int = 3,
) -> CostMeasurement:
    """Measure pure C++ DuckDB execution time, scan metrics, and physical plan."""
    duck_sql = sql if dialect.lower() == "duckdb" else sqlglot.transpile(sql, read=dialect, write="duckdb")[0]
    plan_rows = con.execute(f"EXPLAIN {duck_sql}").fetchall()
    plan_text = "\n".join(str(r[-1]) for r in plan_rows)

    wall_ms: list[float] = []
    cpu_ms: list[float] = []
    last_prof: dict[str, Any] = {}
    for _ in range(repeats):
        prof_str = con.execute(f"EXPLAIN (ANALYZE, FORMAT JSON) {duck_sql}").fetchall()[0][-1]
        prof = json.loads(prof_str)
        last_prof = prof
        q = prof.get("query") or {}
        wall_ms.append(float(q.get("total_time", 0.0)) * 1000.0)
        cpu_ms.append(float(q.get("cpu_time", 0.0)) * 1000.0)

    wall_ms.sort()
    cpu_ms.sort()
    q_m = last_prof.get("query") or {}
    io_m = last_prof.get("io") or {}

    # Extract final output row count from top-level operator (avoids Python tuple materialization)
    row_count = 0
    ops = last_prof.get("operator") or []
    if ops:
        # RESULT_COLLECTOR -> EXPLAIN_ANALYZE -> root query operator
        node = ops[0]
        while node.get("name") in ("RESULT_COLLECTOR", "EXPLAIN_ANALYZE") and node.get("children"):
            node = node["children"][0]
        row_count = int(node.get("intermediate_rows", 0))

    return CostMeasurement(
        engine="duckdb",
        elapsed_ms=round(wall_ms[len(wall_ms) // 2], 3),
        cpu_ms=round(cpu_ms[len(cpu_ms) // 2], 3),
        row_count=row_count,
        rows_scanned=int(q_m.get("total_rows_scanned", 0)),
        row_groups_scanned=int(q_m.get("total_row_groups_scanned", 0)),
        bytes_read=int(io_m.get("total_bytes_read", 0)),
        intermediate_bytes=int(q_m.get("total_intermediate_size_bytes", 0)),
        plan_text=plan_text,
    )


def estimate_bigquery_dry_run_bytes(sql: str, *, project: str | None = None) -> dict[str, Any]:
    """Optional free BigQuery dry-run estimator (requires google-cloud-bigquery + GCP auth)."""
    try:
        from google.cloud import bigquery  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError(
            "google-cloud-bigquery is not installed. Install it only when running BigQuery dry-runs."
        ) from exc

    client = bigquery.Client(project=project)
    job_config = bigquery.QueryJobConfig(dry_run=True, use_query_cache=False)
    job = client.query(sql, job_config=job_config)
    return {
        "total_bytes_processed": job.total_bytes_processed,
        "estimated_tb": (job.total_bytes_processed or 0) / (1024**4),
    }
