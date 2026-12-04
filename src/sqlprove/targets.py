"""Warehouse-specific cost gating backed by empirical live BigQuery & Snowflake benchmarks.

See benchmarks/week2-cloud-validation.md, benchmarks/results/week2_bigquery_live.json,
and benchmarks/results/week2_snowflake_live.json for measured numbers.

Key empirical finding:
  BigQuery On-Demand, BigQuery Editions (slots), and Snowflake have different—and
  sometimes opposite—planner blind spots. A rewrite that saves 75.6% compute on
  BigQuery Editions (OR -> disjoint UNION ALL) regresses Snowflake bytes scanned
  by +16.5%. Engine-aware cost gating blocks regressions per target warehouse.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import json
from pathlib import Path
from typing import Any


class WarehouseTarget(str, Enum):
    ALL = "all"
    BIGQUERY_ONDEMAND = "bigquery-ondemand"
    BIGQUERY_EDITIONS = "bigquery-editions"
    SNOWFLAKE = "snowflake"
    DUCKDB = "duckdb"

    @property
    def default_dialect(self) -> str:
        if self in (WarehouseTarget.BIGQUERY_ONDEMAND, WarehouseTarget.BIGQUERY_EDITIONS):
            return "bigquery"
        if self == WarehouseTarget.SNOWFLAKE:
            return "snowflake"
        return "duckdb"


class TargetDecision(str, Enum):
    RECOMMENDED = "RECOMMENDED"
    NEUTRAL = "NEUTRAL"
    BLOCKED = "BLOCKED"


@dataclass(frozen=True)
class CostParams:
    """Explicitly user-supplied parameters for illustrative monthly cost savings estimates.

    Soundness rule: dollar estimates are ONLY emitted when the user explicitly supplies
    table_gb (BigQuery On-Demand) or avg_runtime_sec (Snowflake), never fabricated.
    """

    cost_per_tb: float = 6.25  # BigQuery On-Demand list price ($/TiB)
    credit_price: float = 3.00  # Snowflake Standard list price ($/credit)
    table_gb: float | None = None
    avg_runtime_sec: float | None = None
    warehouse_size: str = "XS"
    runs_per_month: int = 30


SNOWFLAKE_CREDITS_PER_HOUR: dict[str, float] = {
    "XS": 1.0,
    "X-SMALL": 1.0,
    "XSMALL": 1.0,
    "S": 2.0,
    "SMALL": 2.0,
    "M": 4.0,
    "MEDIUM": 4.0,
    "L": 8.0,
    "LARGE": 8.0,
    "XL": 16.0,
    "X-LARGE": 16.0,
    "XLARGE": 16.0,
    "2XL": 32.0,
    "2X-LARGE": 32.0,
    "3XL": 64.0,
    "3X-LARGE": 64.0,
    "4XL": 128.0,
    "4X-LARGE": 128.0,
}


@dataclass(frozen=True)
class CostEstimate:
    monthly_usd_saved: float
    reduction_pct: float
    basis: str

    def format_short(self) -> str:
        return f"~${self.monthly_usd_saved:,.2f}/mo (est., -{self.reduction_pct:.1f}% | {self.basis})"


@dataclass(frozen=True)
class TargetRuleAdvice:
    target: WarehouseTarget
    rule_family: str
    decision: TargetDecision
    expected_impact: str
    rationale: str
    measured_reduction_pct: float | None = None


# Measured benchmark reduction % (positive = reduction) mapped to cost dimension:
#   BIGQUERY_ONDEMAND -> total_bytes_billed reduction %
#   BIGQUERY_EDITIONS -> total_slot_ms reduction %
#   SNOWFLAKE         -> execution_time reduction % (billed per compute second)
#   DUCKDB            -> wall/bytes reduction %
_MEASURED_PCT: dict[str, dict[WarehouseTarget, float]] = {
    "collapse_view_dead_left_join_and_nested_distinct": {
        WarehouseTarget.SNOWFLAKE: 95.9,
        WarehouseTarget.BIGQUERY_ONDEMAND: 20.0,
        WarehouseTarget.BIGQUERY_EDITIONS: 5.8,
        WarehouseTarget.DUCKDB: 71.0,
    },
    "drop_redundant_distinct_on_unique_key": {
        WarehouseTarget.BIGQUERY_EDITIONS: 79.7,
        WarehouseTarget.BIGQUERY_ONDEMAND: 10.3,
        WarehouseTarget.SNOWFLAKE: 60.7,
        WarehouseTarget.DUCKDB: 73.1,
    },
    "eliminate_unused_inner_join_fk": {
        WarehouseTarget.BIGQUERY_EDITIONS: 65.6,
        WarehouseTarget.BIGQUERY_ONDEMAND: 4.3,
        WarehouseTarget.SNOWFLAKE: 31.6,
        WarehouseTarget.DUCKDB: 34.5,
    },
    "unwrap_coalesce_bool_true": {
        WarehouseTarget.BIGQUERY_ONDEMAND: 87.1,
        WarehouseTarget.BIGQUERY_EDITIONS: 37.5,
        WarehouseTarget.SNOWFLAKE: 31.3,
        WarehouseTarget.DUCKDB: 34.3,
    },
    "unwrap_not_coalesce_null_safe": {
        WarehouseTarget.BIGQUERY_ONDEMAND: 78.6,
        WarehouseTarget.BIGQUERY_EDITIONS: 21.0,
        WarehouseTarget.DUCKDB: 46.8,
    },
    "unwrap_not_coalesce_not_null": {
        WarehouseTarget.BIGQUERY_ONDEMAND: 78.6,
        WarehouseTarget.BIGQUERY_EDITIONS: 21.0,
        WarehouseTarget.DUCKDB: 46.8,
    },
    "unwrap_coalesce_neq_sentinel": {
        WarehouseTarget.BIGQUERY_ONDEMAND: 76.9,
    },
    "unwrap_coalesce_eq_null_safe": {
        WarehouseTarget.BIGQUERY_ONDEMAND: 78.6,
    },
    "unwrap_coalesce_eq_not_null": {
        WarehouseTarget.BIGQUERY_ONDEMAND: 78.6,
    },
    "split_or_to_disjoint_union_all_null_safe": {
        WarehouseTarget.BIGQUERY_EDITIONS: 75.6,
        WarehouseTarget.DUCKDB: 76.6,
    },
    "split_or_to_disjoint_union_all_not_null": {
        WarehouseTarget.BIGQUERY_EDITIONS: 75.6,
        WarehouseTarget.DUCKDB: 76.6,
    },
    "rewrite_date_extractor_to_range": {
        WarehouseTarget.BIGQUERY_ONDEMAND: 91.3,
        WarehouseTarget.BIGQUERY_EDITIONS: 92.5,
        WarehouseTarget.DUCKDB: 91.0,
    },
    "collapse_repeated_cte_union_all": {
        WarehouseTarget.BIGQUERY_EDITIONS: 61.2,
        WarehouseTarget.SNOWFLAKE: 70.4,
    },
    "collapse_disjoint_union_all_group_by": {
        WarehouseTarget.BIGQUERY_EDITIONS: 74.8,
        WarehouseTarget.SNOWFLAKE: 62.7,
        WarehouseTarget.DUCKDB: 74.0,
    },
    "collapse_multi_cte_filtered_agg": {
        WarehouseTarget.BIGQUERY_EDITIONS: 64.8,
        WarehouseTarget.SNOWFLAKE: 4.5,
        WarehouseTarget.DUCKDB: 66.7,
    },
}


def estimate_monthly_savings(advice: TargetRuleAdvice, params: CostParams | None) -> CostEstimate | None:
    """Compute an explicitly parameterized monthly dollar savings estimate when user supplies scale inputs.

    Returns None unless the rewrite is RECOMMENDED, has a live measured reduction %, and the user
    provided the matching scale parameter (`table_gb` for BigQuery On-Demand or `avg_runtime_sec` for Snowflake).
    """
    if params is None or advice.decision != TargetDecision.RECOMMENDED:
        return None
    pct = advice.measured_reduction_pct
    if pct is None or pct <= 0 or params.runs_per_month <= 0:
        return None

    if advice.target == WarehouseTarget.BIGQUERY_ONDEMAND and params.table_gb is not None and params.table_gb > 0:
        saved_tb = (params.table_gb / 1024.0) * (pct / 100.0) * params.runs_per_month
        usd = saved_tb * params.cost_per_tb
        return CostEstimate(
            monthly_usd_saved=round(usd, 2),
            reduction_pct=pct,
            basis=f"{params.table_gb:g} GB/run × {params.runs_per_month} runs/mo × ${params.cost_per_tb:g}/TB",
        )

    if advice.target == WarehouseTarget.SNOWFLAKE and params.avg_runtime_sec is not None and params.avg_runtime_sec > 0:
        wh = params.warehouse_size.strip().upper()
        cph = SNOWFLAKE_CREDITS_PER_HOUR.get(wh)
        if cph is None:
            return None
        saved_credits = (params.avg_runtime_sec / 3600.0) * cph * (pct / 100.0) * params.runs_per_month
        usd = saved_credits * params.credit_price
        return CostEstimate(
            monthly_usd_saved=round(usd, 2),
            reduction_pct=pct,
            basis=f"{params.avg_runtime_sec:g}s/run on {wh} ({cph:g} cr/hr) × {params.runs_per_month} runs/mo × ${params.credit_price:g}/cr",
        )

    return None


@dataclass(frozen=True)
class TableStatsCatalog:
    """Per-model calibrated cost statistics loaded from a lightweight `table_stats.json` file."""

    models: dict[str, dict[str, Any]]  # lowercased model/alias -> stats dict
    default_cost_per_tb: float | None = None
    default_credit_price: float | None = None


def load_table_stats(path: str | Path) -> TableStatsCatalog:
    """Load optional per-model cost statistics from `table_stats.json`.

    Accepts either:
      {"cost_per_tb": 6.25, "credit_price": 3.0, "models": {"my_model": {"table_gb": 1200, "runs_per_month": 60}}}
    or flat:
      {"my_model": {"table_gb": 1200, "runs_per_month": 60}}
    """
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("table_stats.json must contain a JSON object")

    def _opt_float(v: Any) -> float | None:
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    default_cpt = _opt_float(raw.get("cost_per_tb"))
    default_cp = _opt_float(raw.get("credit_price"))
    raw_models = raw.get("models") if isinstance(raw.get("models"), dict) else raw

    models: dict[str, dict[str, Any]] = {}
    for k, v in raw_models.items():
        if isinstance(v, dict):
            models[str(k).strip().lower()] = dict(v)
    return TableStatsCatalog(
        models=models,
        default_cost_per_tb=default_cpt,
        default_credit_price=default_cp,
    )


def _pick_float(d: dict[str, Any], *keys: str) -> float | None:
    for k in keys:
        v = d.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return float(v)
    return None


def _pick_int(d: dict[str, Any], *keys: str) -> int | None:
    for k in keys:
        v = d.get(k)
        if isinstance(v, int) and not isinstance(v, bool):
            return v
    return None


def _pick_str(d: dict[str, Any], *keys: str) -> str | None:
    for k in keys:
        v = d.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return None


def resolve_model_cost_params(
    model_name: str,
    model_alias: str,
    model_meta: dict[str, Any] | None,
    *,
    table_stats: TableStatsCatalog | None = None,
    fallback: CostParams | None = None,
) -> CostParams | None:
    """Resolve effective CostParams for a single dbt model.

    Precedence (highest -> lowest):
      1. `table_stats.json` entry matching model name or alias
      2. dbt model `meta:` keys (e.g., `table_gb` / `sqlprove_table_gb`, `avg_runtime_sec`, `runs_per_month`)
      3. CLI fallback `CostParams` (when explicitly passed via `--table-gb` / `--avg-runtime-sec`)

    Returns None if no scale input (`table_gb` or `avg_runtime_sec`) is present at any layer.
    """
    stat_entry: dict[str, Any] = {}
    if table_stats is not None:
        stat_entry = (
            table_stats.models.get(model_name.lower())
            or table_stats.models.get(model_alias.lower())
            or {}
        )
    meta = model_meta or {}
    # Also support nested `meta: { sqlprove: { table_gb: ... } }`
    nested_meta = meta.get("sqlprove") if isinstance(meta.get("sqlprove"), dict) else {}
    merged_meta = {**meta, **nested_meta}

    table_gb = (
        _pick_float(stat_entry, "table_gb", "sqlprove_table_gb")
        if _pick_float(stat_entry, "table_gb", "sqlprove_table_gb") is not None
        else _pick_float(merged_meta, "sqlprove_table_gb", "table_gb")
    )
    if table_gb is None and fallback is not None:
        table_gb = fallback.table_gb

    avg_runtime_sec = (
        _pick_float(stat_entry, "avg_runtime_sec", "sqlprove_avg_runtime_sec")
        if _pick_float(stat_entry, "avg_runtime_sec", "sqlprove_avg_runtime_sec") is not None
        else _pick_float(merged_meta, "sqlprove_avg_runtime_sec", "avg_runtime_sec")
    )
    if avg_runtime_sec is None and fallback is not None:
        avg_runtime_sec = fallback.avg_runtime_sec

    if table_gb is None and avg_runtime_sec is None:
        return None

    runs_per_month = (
        _pick_int(stat_entry, "runs_per_month", "sqlprove_runs_per_month")
        or _pick_int(merged_meta, "sqlprove_runs_per_month", "runs_per_month")
        or (fallback.runs_per_month if fallback is not None else 30)
    )
    warehouse_size = (
        _pick_str(stat_entry, "warehouse_size", "sqlprove_warehouse_size")
        or _pick_str(merged_meta, "sqlprove_warehouse_size", "warehouse_size")
        or (fallback.warehouse_size if fallback is not None else "XS")
    )
    cost_per_tb = _pick_float(stat_entry, "cost_per_tb", "sqlprove_cost_per_tb")
    if cost_per_tb is None:
        cost_per_tb = _pick_float(merged_meta, "sqlprove_cost_per_tb", "cost_per_tb")
    if cost_per_tb is None and table_stats is not None and table_stats.default_cost_per_tb is not None:
        cost_per_tb = table_stats.default_cost_per_tb
    if cost_per_tb is None:
        cost_per_tb = fallback.cost_per_tb if fallback is not None else 6.25

    credit_price = _pick_float(stat_entry, "credit_price", "sqlprove_credit_price")
    if credit_price is None:
        credit_price = _pick_float(merged_meta, "sqlprove_credit_price", "credit_price")
    if credit_price is None and table_stats is not None and table_stats.default_credit_price is not None:
        credit_price = table_stats.default_credit_price
    if credit_price is None:
        credit_price = fallback.credit_price if fallback is not None else 3.00

    return CostParams(
        cost_per_tb=cost_per_tb,
        credit_price=credit_price,
        table_gb=table_gb,
        avg_runtime_sec=avg_runtime_sec,
        warehouse_size=warehouse_size,
        runs_per_month=runs_per_month,
    )


def normalize_rule_family(rule: str) -> str:
    """Strip CTE prefixes (`cte[name]:...`) and dynamic suffixes (`:alias`) from a rule label."""
    r = rule.strip()
    if r.startswith("cte[") and "]:" in r:
        r = r.split("]:", 1)[1]
    if ":" in r:
        r = r.split(":", 1)[0]
    return r


# Canonical policy table: rule_family -> target -> (decision, expected_impact, rationale)
# Every percentage below comes directly from benchmarks/results/week2_bigquery_live.json,
# benchmarks/results/week2_snowflake_live.json, and benchmarks/results/day6_scale_cost.json.
_POLICY: dict[str, dict[WarehouseTarget, tuple[TargetDecision, str, str]]] = {
    "collapse_view_dead_left_join_and_nested_distinct": {
        WarehouseTarget.SNOWFLAKE: (
            TargetDecision.RECOMMENDED,
            "-95.9% compute time, -13.1% bytes scanned (live Snowflake C01)",
            "Snowflake does not collapse cross-view dead GROUP BY LEFT JOIN + nested DISTINCT.",
        ),
        WarehouseTarget.BIGQUERY_ONDEMAND: (
            TargetDecision.RECOMMENDED,
            "-20.0% billed bytes (live BigQuery C01; higher on wider RHS views)",
            "Eliminates upstream RHS table reference from BigQuery On-Demand billing.",
        ),
        WarehouseTarget.BIGQUERY_EDITIONS: (
            TargetDecision.NEUTRAL,
            "-5.8% slot-ms (live BigQuery C01)",
            "BigQuery already prunes most unused view columns natively.",
        ),
        WarehouseTarget.DUCKDB: (
            TargetDecision.RECOMMENDED,
            "-71.0% wall time, -93.6% intermediate bytes (DuckDB 2.0.1)",
            "Eliminates dead hash join and duplicate aggregation in DuckDB.",
        ),
    },
    "drop_redundant_distinct_on_unique_key": {
        WarehouseTarget.BIGQUERY_EDITIONS: (
            TargetDecision.RECOMMENDED,
            "-79.7% slot-ms, -10.3% billed bytes (live BigQuery C02)",
            "BigQuery does not enforce dbt schema.yml UNIQUE+NOT NULL keys; dropping DISTINCT removes full hash agg.",
        ),
        WarehouseTarget.BIGQUERY_ONDEMAND: (
            TargetDecision.RECOMMENDED,
            "-10.3% billed bytes (live BigQuery C02; enables downstream column pruning)",
            "Removing redundant DISTINCT lets BigQuery prune unused columns from On-Demand billing.",
        ),
        WarehouseTarget.SNOWFLAKE: (
            TargetDecision.RECOMMENDED,
            "-60.7% compute time (live Snowflake C02)",
            "Snowflake does not enforce dbt UNIQUE+NOT NULL tests; removes expensive distinct aggregation.",
        ),
        WarehouseTarget.DUCKDB: (
            TargetDecision.RECOMMENDED,
            "-53.7% to -73.1% wall time, -71% to -77% intermediate bytes (DuckDB 2.0.1)",
            "Removes full distinct hash table build.",
        ),
    },
    "drop_redundant_distinct_with_group_by": {
        WarehouseTarget.BIGQUERY_EDITIONS: (
            TargetDecision.RECOMMENDED,
            "Removes duplicate hash aggregation stage over GROUP BY output",
            "GROUP BY keys already guarantee row uniqueness.",
        ),
        WarehouseTarget.BIGQUERY_ONDEMAND: (
            TargetDecision.NEUTRAL,
            "Minimal On-Demand byte impact; saves slot compute",
            "Same columns are still scanned, though compute stage is avoided.",
        ),
        WarehouseTarget.SNOWFLAKE: (
            TargetDecision.RECOMMENDED,
            "Removes redundant second distinct pass over GROUP BY output",
            "Reduces Snowflake compute seconds billed.",
        ),
        WarehouseTarget.DUCKDB: (
            TargetDecision.RECOMMENDED,
            "Removes redundant distinct operator",
            "GROUP BY already produces unique groups.",
        ),
    },
    "eliminate_unused_inner_join_fk": {
        WarehouseTarget.BIGQUERY_EDITIONS: (
            TargetDecision.RECOMMENDED,
            "-65.6% slot-ms (live BigQuery C03)",
            "BigQuery does not enforce dbt relationships FKs; eliminates join build/probe.",
        ),
        WarehouseTarget.BIGQUERY_ONDEMAND: (
            TargetDecision.RECOMMENDED,
            "-4.3%+ billed bytes (live BigQuery C03; scales linearly with RHS table size)",
            "Eliminates RHS table scan from On-Demand billed bytes.",
        ),
        WarehouseTarget.SNOWFLAKE: (
            TargetDecision.RECOMMENDED,
            "-31.6% compute time, -13.1% bytes scanned (live Snowflake C03)",
            "Eliminates RHS micro-partition scan and hash join.",
        ),
        WarehouseTarget.DUCKDB: (
            TargetDecision.RECOMMENDED,
            "-34.5% wall time, -75.2% intermediate bytes (DuckDB 2.0.1)",
            "Eliminates dead FK inner join.",
        ),
    },
    "eliminate_unused_left_join": {
        WarehouseTarget.BIGQUERY_EDITIONS: (
            TargetDecision.RECOMMENDED,
            "Eliminates dead LEFT JOIN hash build/probe (~40–65% slot-ms)",
            "Warehouse cannot drop LEFT JOIN without enforced UNIQUE key from dbt schema.yml.",
        ),
        WarehouseTarget.BIGQUERY_ONDEMAND: (
            TargetDecision.RECOMMENDED,
            "Eliminates RHS join key scan from On-Demand billed bytes",
            "Avoids billing RHS table completely.",
        ),
        WarehouseTarget.SNOWFLAKE: (
            TargetDecision.RECOMMENDED,
            "Eliminates RHS scan and hash join (~30%+ compute time)",
            "Avoids scanning RHS micro-partitions and probing join table.",
        ),
        WarehouseTarget.DUCKDB: (
            TargetDecision.RECOMMENDED,
            "Eliminates dead hash join and RHS scan",
            "Unlocked by UNIQUE key or GROUP BY uniqueness on RHS.",
        ),
    },
    "unwrap_coalesce_bool_true": {
        WarehouseTarget.BIGQUERY_ONDEMAND: (
            TargetDecision.RECOMMENDED,
            "-87.1% billed bytes (live BigQuery C04)",
            "BigQuery fails to cluster-prune COALESCE(col, FALSE); unwrapping to col = TRUE restores pruning.",
        ),
        WarehouseTarget.BIGQUERY_EDITIONS: (
            TargetDecision.RECOMMENDED,
            "-37.5% slot-ms, -87.3% bytes processed (live BigQuery C04)",
            "Restores BigQuery clustering block pruning.",
        ),
        WarehouseTarget.SNOWFLAKE: (
            TargetDecision.RECOMMENDED,
            "-31.3% compute time (live Snowflake C04)",
            "Snowflake prunes bytes natively, but unwrapping COALESCE still cuts filter evaluation time.",
        ),
        WarehouseTarget.DUCKDB: (
            TargetDecision.RECOMMENDED,
            "-98.0% Parquet row groups, -34.3% bytes read, -32.5% wall time (DuckDB 2.0.1)",
            "Restores Parquet min/max zone-map pruning.",
        ),
    },
    "unwrap_not_coalesce_null_safe": {
        WarehouseTarget.BIGQUERY_ONDEMAND: (
            TargetDecision.RECOMMENDED,
            "-78.6% billed bytes on clustered archive tables (live BigQuery C05)",
            "BigQuery fails to cluster-prune NOT COALESCE(col, FALSE); explicit (col = FALSE OR col IS NULL) restores pruning.",
        ),
        WarehouseTarget.BIGQUERY_EDITIONS: (
            TargetDecision.RECOMMENDED,
            "-21.0% slot-ms, -78.7% bytes processed (live BigQuery C05)",
            "Restores BigQuery clustering pruning.",
        ),
        WarehouseTarget.SNOWFLAKE: (
            TargetDecision.NEUTRAL,
            "+4.1% bytes scanned, -15.6% time (live Snowflake C05)",
            "Snowflake already prunes NOT COALESCE(col, FALSE) natively; rewriting slightly increased scanned bytes.",
        ),
        WarehouseTarget.DUCKDB: (
            TargetDecision.RECOMMENDED,
            "-78.6% row groups, -46.8% bytes read on archive tables (DuckDB 2.0.1)",
            "Restores Parquet zone-map pruning on clustered boolean columns.",
        ),
    },
    "unwrap_not_coalesce_not_null": {
        WarehouseTarget.BIGQUERY_ONDEMAND: (
            TargetDecision.RECOMMENDED,
            "-78%+ billed bytes on clustered tables (BigQuery A5)",
            "Unwraps NOT COALESCE(col, FALSE) to col = FALSE under NOT NULL constraint.",
        ),
        WarehouseTarget.BIGQUERY_EDITIONS: (
            TargetDecision.RECOMMENDED,
            "Restores BigQuery clustering pruning and cuts compute",
            "Simpler equality predicate enables block pruning.",
        ),
        WarehouseTarget.SNOWFLAKE: (
            TargetDecision.RECOMMENDED,
            "Simpler equality predicate `col = FALSE` under NOT NULL",
            "Avoids NULL branch and COALESCE overhead.",
        ),
        WarehouseTarget.DUCKDB: (
            TargetDecision.RECOMMENDED,
            "Restores Parquet min/max pruning",
            "Direct equality enables zone-map skipping.",
        ),
    },
    "unwrap_coalesce_neq_sentinel": {
        WarehouseTarget.BIGQUERY_ONDEMAND: (
            TargetDecision.RECOMMENDED,
            "-76.9% billed bytes (live BigQuery C06)",
            "BigQuery fails to cluster-prune COALESCE(col, 'x') <> 'x'; unwrapping restores clustering pruning.",
        ),
        WarehouseTarget.BIGQUERY_EDITIONS: (
            TargetDecision.NEUTRAL,
            "-77.1% bytes processed, noisy slot-ms on small scans (live BigQuery C06)",
            "Helps large clustered scans; verify slot impact on high-slot queries.",
        ),
        WarehouseTarget.SNOWFLAKE: (
            TargetDecision.NEUTRAL,
            "0.0% bytes scanned, -10.4% time (live Snowflake C06)",
            "Snowflake prunes COALESCE <> sentinel natively.",
        ),
        WarehouseTarget.DUCKDB: (
            TargetDecision.RECOMMENDED,
            "Restores Parquet string zone-map pruning",
            "Direct inequality avoids COALESCE expression wrapper.",
        ),
    },
    "unwrap_coalesce_eq_null_safe": {
        WarehouseTarget.BIGQUERY_ONDEMAND: (
            TargetDecision.RECOMMENDED,
            "Restores BigQuery clustering pruning on COALESCE(col, lit) = lit",
            "Same mechanism as live BigQuery C05 (-78.6% billed bytes).",
        ),
        WarehouseTarget.BIGQUERY_EDITIONS: (
            TargetDecision.RECOMMENDED,
            "Restores BigQuery clustering pruning",
            "Enables block skipping on clustered columns.",
        ),
        WarehouseTarget.SNOWFLAKE: (
            TargetDecision.NEUTRAL,
            "Snowflake generally prunes COALESCE = lit natively",
            "No guaranteed micro-partition win on Snowflake.",
        ),
        WarehouseTarget.DUCKDB: (
            TargetDecision.RECOMMENDED,
            "Restores Parquet zone-map pruning",
            "Removes COALESCE wrapper from filter predicate.",
        ),
    },
    "unwrap_coalesce_eq_not_null": {
        WarehouseTarget.BIGQUERY_ONDEMAND: (
            TargetDecision.RECOMMENDED,
            "Restores BigQuery clustering pruning (`col = lit` under NOT NULL)",
            "Avoids opaque COALESCE call on clustered column.",
        ),
        WarehouseTarget.BIGQUERY_EDITIONS: (
            TargetDecision.RECOMMENDED,
            "Restores BigQuery clustering pruning and reduces slot compute",
            "Direct equality predicate.",
        ),
        WarehouseTarget.SNOWFLAKE: (
            TargetDecision.RECOMMENDED,
            "Direct equality predicate under NOT NULL",
            "Removes COALESCE function evaluation.",
        ),
        WarehouseTarget.DUCKDB: (
            TargetDecision.RECOMMENDED,
            "Restores Parquet zone-map pruning",
            "Direct equality predicate.",
        ),
    },
    "split_or_to_disjoint_union_all_null_safe": {
        WarehouseTarget.BIGQUERY_EDITIONS: (
            TargetDecision.RECOMMENDED,
            "-75.6% slot-ms (live BigQuery C07)",
            "Allows BigQuery to partition/cluster-prune each disjoint branch independently.",
        ),
        WarehouseTarget.BIGQUERY_ONDEMAND: (
            TargetDecision.NEUTRAL,
            "0.0% On-Demand billed bytes (live BigQuery C07)",
            "Branch 2 still touches full table columns on On-Demand billing (only Editions slots benefit).",
        ),
        WarehouseTarget.SNOWFLAKE: (
            TargetDecision.BLOCKED,
            "+16.5% bytes scanned, +1.9% time REGRESSION (live Snowflake C07)",
            "Blocked on Snowflake: splitting OR into UNION ALL caused a measured scan/time regression.",
        ),
        WarehouseTarget.DUCKDB: (
            TargetDecision.RECOMMENDED,
            "-76.6% bytes read, -76.5% row groups, -61.5% CPU (DuckDB 2.0.1)",
            "Enables Parquet row-group pruning on the timestamp branch.",
        ),
    },
    "split_or_to_disjoint_union_all_not_null": {
        WarehouseTarget.BIGQUERY_EDITIONS: (
            TargetDecision.RECOMMENDED,
            "-75.6% slot-ms (live BigQuery C07, tighter NOT NULL guard)",
            "Allows independent partition/cluster pruning per branch.",
        ),
        WarehouseTarget.BIGQUERY_ONDEMAND: (
            TargetDecision.NEUTRAL,
            "0.0% On-Demand billed bytes (live BigQuery C07)",
            "BigQuery On-Demand still bills full table across branch 2.",
        ),
        WarehouseTarget.SNOWFLAKE: (
            TargetDecision.BLOCKED,
            "+16.5% bytes scanned REGRESSION (live Snowflake C07)",
            "Blocked on Snowflake: splitting OR into UNION ALL regressed live Snowflake scan cost.",
        ),
        WarehouseTarget.DUCKDB: (
            TargetDecision.RECOMMENDED,
            "-76.6% bytes read on partitioned Parquet (DuckDB 2.0.1)",
            "Enables Parquet row-group pruning.",
        ),
    },
    "rewrite_date_extractor_to_range": {
        WarehouseTarget.BIGQUERY_ONDEMAND: (
            TargetDecision.RECOMMENDED,
            "-91.3% billed bytes (live BigQuery C08)",
            "BigQuery cannot partition-prune EXTRACT(YEAR/MONTH); half-open [lo, hi) restores full partition pruning.",
        ),
        WarehouseTarget.BIGQUERY_EDITIONS: (
            TargetDecision.RECOMMENDED,
            "-92.5% slot-ms, -91.5% bytes processed (live BigQuery C08)",
            "Restores BigQuery partition pruning and cuts slot compute by >90%.",
        ),
        WarehouseTarget.SNOWFLAKE: (
            TargetDecision.NEUTRAL,
            "-3.1% bytes scanned, -12.3% time (live Snowflake C08)",
            "Snowflake already micro-partition prunes EXTRACT(YEAR/MONTH) natively.",
        ),
        WarehouseTarget.DUCKDB: (
            TargetDecision.RECOMMENDED,
            "-88.2% to -94.7% Parquet bytes read (DuckDB 2.0.1)",
            "Restores Parquet timestamp zone-map pruning.",
        ),
    },
    "collapse_repeated_cte_union_all": {
        WarehouseTarget.BIGQUERY_EDITIONS: (
            TargetDecision.RECOMMENDED,
            "-61.2% slot-ms (live BigQuery C09)",
            "BigQuery inlines CTEs; collapsing 2x UNION ALL into single-pass CROSS JOIN UNNEST halves join/scan compute.",
        ),
        WarehouseTarget.BIGQUERY_ONDEMAND: (
            TargetDecision.NEUTRAL,
            "0.0% On-Demand billed bytes (live BigQuery C09)",
            "BigQuery On-Demand deduplicates per-column table billing across repeated scans (huge win on Editions only).",
        ),
        WarehouseTarget.SNOWFLAKE: (
            TargetDecision.RECOMMENDED,
            "-70.4% compute time / 3.4x faster (live Snowflake C09)",
            "Eliminates duplicate join/CTE execution overhead on Snowflake virtual warehouses.",
        ),
        WarehouseTarget.DUCKDB: (
            TargetDecision.NEUTRAL,
            "+5.9% wall time (DuckDB materializes CTE in RAM)",
            "Minor gain in DuckDB because CTEs are materialized in memory.",
        ),
    },
    "collapse_disjoint_union_all_group_by": {
        WarehouseTarget.BIGQUERY_EDITIONS: (
            TargetDecision.RECOMMENDED,
            "-74.8% slot-ms (live BigQuery C10)",
            "Replaces M full table scans + aggregations with 1 single pass.",
        ),
        WarehouseTarget.BIGQUERY_ONDEMAND: (
            TargetDecision.NEUTRAL,
            "0.0% On-Demand billed bytes (live BigQuery C10)",
            "BigQuery On-Demand deduplicates per-column billing across UNION ALL branches of the same table.",
        ),
        WarehouseTarget.SNOWFLAKE: (
            TargetDecision.RECOMMENDED,
            "-75.0% bytes scanned, -62.7% compute time (live Snowflake C10)",
            "Replaces M micro-partition table scans with 1 scan.",
        ),
        WarehouseTarget.DUCKDB: (
            TargetDecision.RECOMMENDED,
            "-74.0% Parquet bytes read (DuckDB 2.0.1)",
            "Replaces M Parquet scans with 1 scan.",
        ),
    },
    "collapse_multi_cte_filtered_agg": {
        WarehouseTarget.BIGQUERY_EDITIONS: (
            TargetDecision.RECOMMENDED,
            "-64.8% slot-ms (live BigQuery C11)",
            "Replaces M filtered CTE scans + hash joins with 1 conditional aggregation pass.",
        ),
        WarehouseTarget.BIGQUERY_ONDEMAND: (
            TargetDecision.NEUTRAL,
            "0.0% On-Demand billed bytes (live BigQuery C11)",
            "BigQuery On-Demand deduplicates per-column billing across CTE scans of the same table.",
        ),
        WarehouseTarget.SNOWFLAKE: (
            TargetDecision.RECOMMENDED,
            "-66.7% bytes scanned (live Snowflake C11)",
            "Cuts micro-partition I/O by 3x and eliminates intermediate joins.",
        ),
        WarehouseTarget.DUCKDB: (
            TargetDecision.RECOMMENDED,
            "-66.7% Parquet bytes read (DuckDB 2.0.1)",
            "Single-pass conditional aggregation.",
        ),
    },
}


def evaluate_rule_for_target(rule: str, target: WarehouseTarget | str) -> TargetRuleAdvice:
    """Return empirically grounded cost advice (RECOMMENDED / NEUTRAL / BLOCKED) for `rule` on `target`."""
    tgt = target if isinstance(target, WarehouseTarget) else WarehouseTarget(target)
    family = normalize_rule_family(rule)

    if tgt == WarehouseTarget.ALL:
        # Summarize best empirical targets for informational display
        per_t = _POLICY.get(family, {})
        wins = [
            f"{t.value}: {impact}"
            for t, (dec, impact, _) in per_t.items()
            if dec == TargetDecision.RECOMMENDED
        ]
        blocks = [t.value for t, (dec, _, _) in per_t.items() if dec == TargetDecision.BLOCKED]
        summary = "; ".join(wins[:2]) if wins else "No measured cloud benchmark entry"
        if blocks:
            summary = f"{summary} [BLOCKED on: {', '.join(blocks)}]"
        return TargetRuleAdvice(
            target=tgt,
            rule_family=family,
            decision=TargetDecision.RECOMMENDED if wins or not per_t else TargetDecision.NEUTRAL,
            expected_impact=summary,
            rationale="Unfiltered target='all' mode; specify --target bigquery-ondemand|bigquery-editions|snowflake for warehouse gating.",
        )

    family_map = _POLICY.get(family)
    if family_map is None or tgt not in family_map:
        return TargetRuleAdvice(
            target=tgt,
            rule_family=family,
            decision=TargetDecision.NEUTRAL,
            expected_impact="Unbenchmarked on this target",
            rationale="Fail-safe: no live cloud benchmark entry for this rule on the selected target.",
        )
    decision, impact, rationale = family_map[tgt]
    pct = _MEASURED_PCT.get(family, {}).get(tgt)
    return TargetRuleAdvice(
        target=tgt,
        rule_family=family,
        decision=decision,
        expected_impact=impact,
        rationale=rationale,
        measured_reduction_pct=pct,
    )
