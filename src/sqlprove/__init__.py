"""Proof-carrying SQL equivalence verifier and cost optimizer."""

from sqlprove.audit import ManifestAuditReport, audit_dbt_manifest
from sqlprove.dbt_manifest import DbtManifest, load_dbt_manifest, unfold_upstream_views
from sqlprove.prover import ProofStatus, VerificationResult, prove_equivalence
from sqlprove.schema import ColumnSpec, Schema, TableSpec, infer_conservative_schema
from sqlprove.targets import (
    CostEstimate,
    CostParams,
    TargetDecision,
    TargetRuleAdvice,
    WarehouseTarget,
    estimate_monthly_savings,
    evaluate_rule_for_target,
)

__version__ = "0.2.0"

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
    "TargetDecision",
    "TargetRuleAdvice",
    "VerificationResult",
    "WarehouseTarget",
    "audit_dbt_manifest",
    "estimate_monthly_savings",
    "evaluate_rule_for_target",
    "infer_conservative_schema",
    "load_dbt_manifest",
    "prove_equivalence",
    "unfold_upstream_views",
]
