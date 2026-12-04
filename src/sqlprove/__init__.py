"""Proof-carrying SQL equivalence verifier and cost optimizer."""

from sqlprove.audit import ManifestAuditReport, audit_dbt_manifest
from sqlprove.dbt_manifest import DbtManifest, load_dbt_manifest, unfold_upstream_views
from sqlprove.prover import ProofStatus, VerificationResult, prove_equivalence
from sqlprove.schema import ColumnSpec, Schema, TableSpec
from sqlprove.targets import TargetDecision, TargetRuleAdvice, WarehouseTarget, evaluate_rule_for_target

__version__ = "0.1.0"

__all__ = [
    "__version__",
    "ColumnSpec",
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
    "evaluate_rule_for_target",
    "load_dbt_manifest",
    "prove_equivalence",
    "unfold_upstream_views",
]
