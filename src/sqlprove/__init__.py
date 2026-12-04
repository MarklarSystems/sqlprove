"""Proof-carrying SQL equivalence verifier and cost optimizer."""

from sqlprove.audit import ManifestAuditReport, audit_dbt_manifest
from sqlprove.dbt_manifest import DbtManifest, load_dbt_manifest, unfold_upstream_views
from sqlprove.prover import ProofStatus, VerificationResult, prove_equivalence
from sqlprove.schema import ColumnSpec, Schema, TableSpec, infer_conservative_schema
from sqlprove.targets import (
    CostEstimate,
    CostParams,
    TableStatsCatalog,
    TargetDecision,
    TargetRuleAdvice,
    WarehouseTarget,
    estimate_monthly_savings,
    evaluate_rule_for_target,
    load_table_stats,
    resolve_model_cost_params,
)

__version__ = "0.3.1"

__all__ = [
    "__version__",
    "ColumnSpec",
    "CostEstimate",
    "CostParams",
    "DbtManifest",
    "ManifestAuditReport",
    "ProofStatus",
    "Schema",
    "TableSpec",
    "TableStatsCatalog",
    "TargetDecision",
    "TargetRuleAdvice",
    "VerificationResult",
    "WarehouseTarget",
    "audit_dbt_manifest",
    "estimate_monthly_savings",
    "evaluate_rule_for_target",
    "infer_conservative_schema",
    "load_dbt_manifest",
    "load_table_stats",
    "prove_equivalence",
    "resolve_model_cost_params",
    "unfold_upstream_views",
]
