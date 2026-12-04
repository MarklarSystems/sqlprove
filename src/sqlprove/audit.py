"""End-to-end dbt manifest audit orchestrator: compiled SQL + view unfolding + formal proof + warehouse gating."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlprove.dbt_manifest import (
    DbtManifest,
    build_schema_for_query,
    load_dbt_manifest,
    unfold_upstream_views,
)
from sqlprove.prover import ProofStatus
from sqlprove.rewrites import (
    RewriteCandidate,
    only_verified,
    verify_rewrites,
    verify_rewrites_with_ctes,
)
from sqlprove.schema import DbtModelConstraints, load_dbt_schema_constraints
from sqlprove.targets import (
    CostParams,
    TableStatsCatalog,
    TargetDecision,
    WarehouseTarget,
    estimate_monthly_savings,
    load_table_stats,
    resolve_model_cost_params,
)


@dataclass(frozen=True)
class ModelAuditFinding:
    model_name: str
    file_path: str
    materialized: str
    original_sql: str
    unfolded_views: tuple[str, ...]
    skipped_views: tuple[str, ...]
    recommended: tuple[RewriteCandidate, ...]
    neutral: tuple[RewriteCandidate, ...]
    blocked: tuple[RewriteCandidate, ...]
    unsafe_counterexamples: int
    unsupported: int
    model_cost_params: CostParams | None = None
    error: str | None = None

    def effective_cost_params(self, fallback: CostParams | None = None) -> CostParams | None:
        return self.model_cost_params if self.model_cost_params is not None else fallback

    def to_dict(self, cost_params: CostParams | None = None) -> dict[str, Any]:
        eff_cp = self.effective_cost_params(cost_params)

        def _ser(c: RewriteCandidate) -> dict[str, Any]:
            est = estimate_monthly_savings(c.target_advice, eff_cp) if c.target_advice else None
            return {
                "rule": c.rule,
                "proof_status": c.verification.status.value,
                "proof_rule": c.verification.rule_name,
                "proof_reason": c.verification.reason,
                "target_decision": c.target_advice.decision.value if c.target_advice else None,
                "expected_impact": c.target_advice.expected_impact if c.target_advice else None,
                "target_rationale": c.target_advice.rationale if c.target_advice else None,
                "estimated_monthly_usd": est.monthly_usd_saved if est else None,
                "estimate_basis": est.basis if est else None,
                "rewritten_sql": c.rewritten_sql,
            }

        return {
            "model_name": self.model_name,
            "file_path": self.file_path,
            "materialized": self.materialized,
            "unfolded_views": list(self.unfolded_views),
            "skipped_views": list(self.skipped_views),
            "recommended": [_ser(c) for c in self.recommended],
            "neutral": [_ser(c) for c in self.neutral],
            "blocked": [_ser(c) for c in self.blocked],
            "unsafe_counterexamples": self.unsafe_counterexamples,
            "unsupported": self.unsupported,
            "error": self.error,
        }


@dataclass(frozen=True)
class ManifestAuditReport:
    manifest_path: str
    target: WarehouseTarget
    dialect: str
    models_total: int
    models_compiled: int
    models_audited: int
    models_with_recommended: int
    total_recommended: int
    total_neutral: int
    total_blocked_by_target: int
    total_unsafe_counterexamples: int
    total_unsupported: int
    findings: tuple[ModelAuditFinding, ...]

    def has_reportable_findings(self, *, show_all: bool = False) -> bool:
        if self.total_recommended > 0:
            return True
        if show_all and (self.total_neutral > 0 or self.total_blocked_by_target > 0):
            return True
        return False

    def to_dict(self, cost_params: CostParams | None = None) -> dict[str, Any]:
        est_total = 0.0
        has_est = False
        for f in self.findings:
            eff_cp = f.effective_cost_params(cost_params)
            for c in f.recommended:
                if c.target_advice is not None:
                    est = estimate_monthly_savings(c.target_advice, eff_cp)
                    if est is not None:
                        est_total += est.monthly_usd_saved
                        has_est = True
        return {
            "manifest_path": self.manifest_path,
            "target": self.target.value,
            "dialect": self.dialect,
            "summary": {
                "models_total": self.models_total,
                "models_compiled": self.models_compiled,
                "models_audited": self.models_audited,
                "models_with_recommended": self.models_with_recommended,
                "total_recommended": self.total_recommended,
                "total_neutral": self.total_neutral,
                "total_blocked_by_target": self.total_blocked_by_target,
                "total_unsafe_counterexamples": self.total_unsafe_counterexamples,
                "total_unsupported": self.total_unsupported,
                "estimated_monthly_usd_total": round(est_total, 2) if has_est else None,
            },
            "findings": [f.to_dict(cost_params=cost_params) for f in self.findings],
        }

    def to_text(self, *, show_all: bool = False, cost_params: CostParams | None = None) -> str:
        lines = [
            f"sqlprove audit — target={self.target.value} dialect={self.dialect}",
            f"Manifest: {self.manifest_path}",
            (
                f"Models: {self.models_audited}/{self.models_total} audited ({self.models_compiled} compiled) | "
                f"RECOMMENDED: {self.total_recommended} (across {self.models_with_recommended} models) | "
                f"NEUTRAL: {self.total_neutral} | BLOCKED(target): {self.total_blocked_by_target} | "
                f"UNSAFE(counterexample): {self.total_unsafe_counterexamples}"
            ),
            "",
        ]
        shown = 0
        for f in self.findings:
            cands = list(f.recommended)
            if show_all:
                cands.extend(f.neutral)
                cands.extend(f.blocked)
            if not cands:
                continue
            shown += 1
            unfold_note = f" [unfolded views: {', '.join(f.unfolded_views)}]" if f.unfolded_views else ""
            lines.append(f"Model: {f.model_name} ({f.file_path}, {f.materialized}){unfold_note}")
            eff_cp = f.effective_cost_params(cost_params)
            for c in cands:
                dec = c.target_advice.decision.value if c.target_advice else "VERIFIED"
                imp = c.target_advice.expected_impact if c.target_advice else ""
                est = estimate_monthly_savings(c.target_advice, eff_cp) if c.target_advice else None
                lines.append(
                    f"  [{dec:11s}] [{c.verification.status.value}] {c.rule}"
                )
                if imp:
                    lines.append(f"      Impact : {imp}")
                if est is not None:
                    lines.append(f"      Est. $ : {est.format_short()}")
                lines.append(f"      Proof  : {c.verification.reason}")
                lines.append(f"      SQL    : {c.rewritten_sql}")
            lines.append("")
        if shown == 0:
            lines.append("No target-recommended verified rewrites found (use --show-all to inspect neutral/blocked verified rewrites).")
        return "\n".join(lines).rstrip()

    def to_markdown(self, *, show_all: bool = False, cost_params: CostParams | None = None) -> str:
        lines = [
            f"## `sqlprove` Audit Report (`target={self.target.value}`, `dialect={self.dialect}`)",
            "",
            f"- **Models audited:** {self.models_audited} / {self.models_total} ({self.models_compiled} compiled)",
            f"- **Recommended verified rewrites:** **{self.total_recommended}** across **{self.models_with_recommended}** model(s)",
            f"- **Neutral on `{self.target.value}`:** {self.total_neutral} | **Blocked (measured regression):** {self.total_blocked_by_target}",
            f"- **Unsafe candidates auto-blocked (`COUNTEREXAMPLE_FOUND`):** {self.total_unsafe_counterexamples}",
            "",
        ]
        rows: list[str] = []
        for f in self.findings:
            cands = list(f.recommended) + (list(f.neutral) + list(f.blocked) if show_all else [])
            eff_cp = f.effective_cost_params(cost_params)
            for c in cands:
                dec = c.target_advice.decision.value if c.target_advice else "VERIFIED"
                imp = c.target_advice.expected_impact if c.target_advice else ""
                est = estimate_monthly_savings(c.target_advice, eff_cp) if c.target_advice else None
                if est is not None:
                    imp = f"{est.format_short()} — {imp}"
                rows.append(
                    f"| `{f.model_name}` | `{dec}` | `{c.verification.status.value}` | `{c.rule}` | {imp} |"
                )
        if rows:
            lines.extend(
                [
                    "| Model | Target Verdict | Proof Tier | Rewrite Rule | Expected Warehouse Impact |",
                    "|---|---|---|---|---|",
                    *rows,
                ]
            )
        else:
            lines.append("_No target-recommended verified rewrites found._")
        return "\n".join(lines)

    def to_github_pr(self, *, show_all: bool = False, cost_params: CostParams | None = None) -> str:
        """Render a rich GitHub PR comment with proof badges, optional parameterized $/mo estimates, and collapsible SQL diffs."""
        est_total = 0.0
        has_est = False
        for f in self.findings:
            eff_cp = f.effective_cost_params(cost_params)
            for c in f.recommended:
                if c.target_advice is not None:
                    est = estimate_monthly_savings(c.target_advice, eff_cp)
                    if est is not None:
                        est_total += est.monthly_usd_saved
                        has_est = True

        lines = [
            f"## 🛡️ `sqlprove` Verified SQL Cost Audit (`target={self.target.value}`)",
            "",
            "| Metric | Count |",
            "|---|---:|",
            f"| Models audited (`dbt compile`) | {self.models_audited} / {self.models_total} |",
            f"| **Verified & Recommended rewrites** | **{self.total_recommended}** (across {self.models_with_recommended} model(s)) |",
            f"| Blocked regressions on `{self.target.value}` | {self.total_blocked_by_target} |",
            f"| Unsafe rewrites auto-blocked (`COUNTEREXAMPLE_FOUND`) | {self.total_unsafe_counterexamples} |",
        ]
        if has_est:
            lines.append(f"| **Parameterized Est. Savings** | **~${est_total:,.2f}/mo** *(illustrative)* |")
        lines.append("")

        shown = 0
        for f in self.findings:
            cands = list(f.recommended) + (list(f.neutral) + list(f.blocked) if show_all else [])
            if not cands:
                continue
            shown += 1
            unfold_str = f" · unfolded views: `{', '.join(f.unfolded_views)}`" if f.unfolded_views else ""
            lines.append(f"### `{f.model_name}` (`{f.file_path}`{unfold_str})")
            lines.append("")
            eff_cp = f.effective_cost_params(cost_params)
            for c in cands:
                dec = c.target_advice.decision if c.target_advice else TargetDecision.RECOMMENDED
                dec_badge = {
                    TargetDecision.RECOMMENDED: "✅ **RECOMMENDED**",
                    TargetDecision.NEUTRAL: "ℹ️ **NEUTRAL**",
                    TargetDecision.BLOCKED: "⛔ **BLOCKED (regression on target)**",
                }[dec]
                proof_badge = f"`{c.verification.status.value}`"
                if c.verification.rule_name:
                    proof_badge += f" (`{c.verification.rule_name}`)"
                est = estimate_monthly_savings(c.target_advice, eff_cp) if c.target_advice else None
                lines.append(f"- {dec_badge} · **Verified Safe:** {proof_badge} · Rule: `{c.rule}`")
                if c.target_advice:
                    lines.append(f"  - **Warehouse Impact (`{self.target.value}`):** {c.target_advice.expected_impact}")
                if est is not None:
                    lines.append(f"  - **Estimated Savings:** **{est.format_short()}**")
                lines.append(f"  - **Formal Proof:** {c.verification.reason}")
                lines.append("")
                lines.append(f"<details><summary>View verified SQL diff for <code>{f.model_name}</code> (<code>{c.rule}</code>)</summary>")
                lines.append("")
                lines.append("**Before (Original compiled SQL):**")
                lines.append("```sql")
                lines.append(f.original_sql.strip())
                lines.append("```")
                lines.append("")
                lines.append("**After (Formally verified rewrite):**")
                lines.append("```sql")
                lines.append(c.rewritten_sql.strip())
                lines.append("```")
                lines.append("</details>")
                lines.append("")

        if shown == 0:
            lines.append("_✅ No target-recommended verified rewrites found for the audited models._")
            lines.append("")

        lines.append("---")
        if not has_est:
            if self.target == WarehouseTarget.BIGQUERY_ONDEMAND:
                tip = "Pass `--table-gb 500 --runs-per-month 30 --cost-per-tb 6.25` for parameterized $/mo estimates."
            elif self.target == WarehouseTarget.SNOWFLAKE:
                tip = "Pass `--avg-runtime-sec 60 --warehouse-size M --runs-per-month 30 --credit-price 3.0` for parameterized $/mo estimates."
            else:
                tip = "Specify `--target bigquery-ondemand` (with `--table-gb`) or `--target snowflake` (with `--avg-runtime-sec`) for parameterized $/mo estimates."
            lines.append(f"<sub>Verified 100% locally by `sqlprove` (Z3 SMT + DuckDB, zero warehouse data accessed). {tip}</sub>")
        else:
            lines.append(
                "<sub>Verified 100% locally by `sqlprove` (Z3 SMT + DuckDB, zero warehouse data accessed). "
                "Dollar amounts are parameterized estimates combining your supplied table/runtime inputs with live cloud benchmark percentages.</sub>"
            )
        return "\n".join(lines)


def _infer_dialect(target: WarehouseTarget, manifest: DbtManifest, explicit_dialect: str | None) -> str:
    if explicit_dialect:
        return explicit_dialect
    if target != WarehouseTarget.ALL:
        return target.default_dialect
    adapter = (manifest.adapter_type or "").lower()
    if adapter in ("bigquery", "snowflake", "duckdb", "postgres", "redshift", "spark", "databricks", "trino"):
        return adapter
    return "duckdb"


def resolve_manifest_path(path: str | Path) -> Path:
    """Accept either a manifest.json file or a dbt project directory containing target/manifest.json."""
    p = Path(path)
    if p.is_file():
        return p
    cand = p / "target" / "manifest.json"
    if cand.is_file():
        return cand
    raise FileNotFoundError(
        f"Could not find dbt manifest.json at '{p}' or '{cand}'. Run `dbt compile` first."
    )


def audit_dbt_manifest(
    path: str | Path,
    *,
    target: WarehouseTarget | str = WarehouseTarget.ALL,
    dialect: str | None = None,
    models: set[str] | None = None,
    unfold_views: bool = True,
    extra_dbt_schema: str | Path | None = None,
    table_stats_path: str | Path | None = None,
    cost_params: CostParams | None = None,
    bound: int = 2,
    timeout_ms: int = 5_000,
    confirm_in_duckdb: bool = True,
) -> ManifestAuditReport:
    """Audit compiled models in a dbt `target/manifest.json` with formal proofs and warehouse gating."""
    tgt = target if isinstance(target, WarehouseTarget) else WarehouseTarget(target)
    manifest_path = resolve_manifest_path(path)
    manifest = load_dbt_manifest(manifest_path)
    eff_dialect = _infer_dialect(tgt, manifest, dialect)

    extra_constraints: dict[str, DbtModelConstraints] | None = None
    if extra_dbt_schema is not None:
        extra_constraints = load_dbt_schema_constraints(extra_dbt_schema)

    stats_catalog: TableStatsCatalog | None = None
    if table_stats_path is not None:
        stats_catalog = load_table_stats(table_stats_path)

    selected = sorted(manifest.models.values(), key=lambda m: (m.original_file_path, m.name))
    if models:
        wanted = {m.strip().lower() for m in models if m.strip()}
        selected = [m for m in selected if m.name.lower() in wanted or m.alias.lower() in wanted]

    findings: list[ModelAuditFinding] = []
    models_compiled = 0
    models_audited = 0

    for model in selected:
        if not model.compiled_sql or not model.compiled_sql.strip():
            findings.append(
                ModelAuditFinding(
                    model_name=model.name,
                    file_path=model.original_file_path,
                    materialized=model.materialized,
                    original_sql="",
                    unfolded_views=(),
                    skipped_views=(),
                    recommended=(),
                    neutral=(),
                    blocked=(),
                    unsafe_counterexamples=0,
                    unsupported=0,
                    error="Not compiled (run `dbt compile` to populate compiled_code)",
                )
            )
            continue

        models_compiled += 1
        all_cands: list[RewriteCandidate] = []
        unfolded_views: tuple[str, ...] = ()
        skipped_views: tuple[str, ...] = ()
        parse_err: str | None = None

        try:
            # 1. Single-model + own-CTE rewrites on compiled SQL
            base_schema = build_schema_for_query(
                model.compiled_sql,
                manifest,
                dialect=eff_dialect,
                extra_dbt_constraints=extra_constraints,
            )
            if base_schema is not None:
                all_cands.extend(
                    verify_rewrites_with_ctes(
                        model.compiled_sql,
                        base_schema,
                        dialect=eff_dialect,
                        target=tgt,
                        bound=bound,
                        timeout_ms=timeout_ms,
                        confirm_in_duckdb=confirm_in_duckdb,
                    )
                )

            # 2. Cross-model view unfolding (top-level rewrites only to avoid duplicating upstream view rules)
            if unfold_views:
                unfolded = unfold_upstream_views(model, manifest, dialect=eff_dialect)
                unfolded_views = unfolded.unfolded_views
                skipped_views = unfolded.skipped_views
                if unfolded_views and unfolded.sql:
                    unfolded_schema = build_schema_for_query(
                        unfolded.sql,
                        manifest,
                        dialect=eff_dialect,
                        extra_dbt_constraints=extra_constraints,
                    )
                    if unfolded_schema is not None:
                        seen_sql = {c.rewritten_sql for c in all_cands}
                        for c in verify_rewrites(
                            unfolded.sql,
                            unfolded_schema,
                            dialect=eff_dialect,
                            target=tgt,
                            bound=bound,
                            timeout_ms=timeout_ms,
                            confirm_in_duckdb=confirm_in_duckdb,
                        ):
                            if c.rewritten_sql not in seen_sql:
                                all_cands.append(c)
                                seen_sql.add(c.rewritten_sql)
            models_audited += 1
        except Exception as exc:
            parse_err = f"{type(exc).__name__}: {exc}"

        verified = only_verified(all_cands)
        rec = tuple(
            c for c in verified if c.target_advice is None or c.target_advice.decision == TargetDecision.RECOMMENDED
        )
        neu = tuple(
            c for c in verified if c.target_advice is not None and c.target_advice.decision == TargetDecision.NEUTRAL
        )
        blk = tuple(
            c for c in verified if c.target_advice is not None and c.target_advice.decision == TargetDecision.BLOCKED
        )
        ce_cnt = sum(1 for c in all_cands if c.verification.status == ProofStatus.COUNTEREXAMPLE_FOUND)
        unsup_cnt = sum(1 for c in all_cands if c.verification.status == ProofStatus.UNSUPPORTED)

        model_cp = resolve_model_cost_params(
            model.name,
            model.alias,
            model.meta,
            table_stats=stats_catalog,
            fallback=cost_params,
        )
        findings.append(
            ModelAuditFinding(
                model_name=model.name,
                file_path=model.original_file_path,
                materialized=model.materialized,
                original_sql=model.compiled_sql,
                unfolded_views=unfolded_views,
                skipped_views=skipped_views,
                recommended=rec,
                neutral=neu,
                blocked=blk,
                unsafe_counterexamples=ce_cnt,
                unsupported=unsup_cnt,
                model_cost_params=model_cp,
                error=parse_err,
            )
        )

    return ManifestAuditReport(
        manifest_path=str(manifest_path),
        target=tgt,
        dialect=eff_dialect,
        models_total=len(selected),
        models_compiled=models_compiled,
        models_audited=models_audited,
        models_with_recommended=sum(1 for f in findings if f.recommended),
        total_recommended=sum(len(f.recommended) for f in findings),
        total_neutral=sum(len(f.neutral) for f in findings),
        total_blocked_by_target=sum(len(f.blocked) for f in findings),
        total_unsafe_counterexamples=sum(f.unsafe_counterexamples for f in findings),
        total_unsupported=sum(f.unsupported for f in findings),
        findings=tuple(findings),
    )
