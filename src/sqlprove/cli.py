"""CLI entrypoint for sqlprove."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from sqlprove import __version__
from sqlprove.audit import audit_dbt_manifest
from sqlprove.corpus import scan_directory
from sqlprove.prover import ProofStatus, prove_equivalence
from sqlprove.rewrites import only_recommended, only_verified, verify_rewrites_with_ctes
from sqlprove.schema import (
    ColumnSpec,
    Schema,
    TableSpec,
    infer_conservative_schema,
    load_dbt_schema_constraints,
)
from sqlprove.targets import (
    CostParams,
    TargetDecision,
    WarehouseTarget,
    estimate_monthly_savings,
)


def _add_cost_args(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--cost-per-tb",
        type=float,
        default=6.25,
        help="BigQuery On-Demand price in USD per TB scanned (default: 6.25)",
    )
    p.add_argument(
        "--credit-price",
        type=float,
        default=3.00,
        help="Snowflake credit price in USD (default: 3.00)",
    )
    p.add_argument(
        "--table-gb",
        type=float,
        default=None,
        help="Optional average GB scanned per run (enables parameterized BigQuery On-Demand $/mo estimate)",
    )
    p.add_argument(
        "--avg-runtime-sec",
        type=float,
        default=None,
        help="Optional average runtime in seconds per run (enables parameterized Snowflake $/mo estimate)",
    )
    p.add_argument(
        "--warehouse-size",
        default="XS",
        help="Snowflake warehouse size for credit estimate (XS, S, M, L, XL, 2XL, 3XL, 4XL; default: XS)",
    )
    p.add_argument(
        "--runs-per-month",
        type=int,
        default=30,
        help="Estimated monthly query runs for parameterized $/mo calculation (default: 30)",
    )


def _cost_params_from_args(args: argparse.Namespace) -> CostParams | None:
    if args.table_gb is None and args.avg_runtime_sec is None:
        return None
    return CostParams(
        cost_per_tb=args.cost_per_tb,
        credit_price=args.credit_price,
        table_gb=args.table_gb,
        avg_runtime_sec=args.avg_runtime_sec,
        warehouse_size=args.warehouse_size,
        runs_per_month=args.runs_per_month,
    )


def _run_demo() -> int:
    schema_with_uk = Schema(
        tables={
            "orders": TableSpec(
                name="orders",
                columns=(
                    ColumnSpec("id", nullable=False),
                    ColumnSpec("customer_id", nullable=True),
                    ColumnSpec("amount", nullable=True),
                ),
                primary_key=("id",),
            ),
            "customers": TableSpec(
                name="customers",
                columns=(
                    ColumnSpec("id", nullable=False),
                    ColumnSpec("tier", nullable=True),
                ),
                primary_key=("id",),
            ),
            "blocked": TableSpec(
                name="blocked",
                columns=(ColumnSpec("customer_id", nullable=True),),
            ),
        }
    )
    schema_no_uk = Schema(
        tables={
            **schema_with_uk.tables,
            "customers": TableSpec(
                name="customers",
                columns=(
                    ColumnSpec("id", nullable=True),
                    ColumnSpec("tier", nullable=True),
                ),
            ),
        }
    )

    cases = [
        (
            "SAFE: Drop unused LEFT JOIN when RHS key is UNIQUE (dbt unique test)",
            schema_with_uk,
            "SELECT o.id, o.amount FROM orders o LEFT JOIN customers c ON o.customer_id = c.id",
            "SELECT o.id, o.amount FROM orders o",
        ),
        (
            "BUG CAUGHT: Dropping unused LEFT JOIN WITHOUT UNIQUE constraint (join multiplication!)",
            schema_no_uk,
            "SELECT o.id, o.amount FROM orders o LEFT JOIN customers c ON o.customer_id = c.id",
            "SELECT o.id, o.amount FROM orders o",
        ),
        (
            "BUG CAUGHT: LLM moves LEFT JOIN ON-predicate into WHERE (drops unmatched NULL rows!)",
            schema_with_uk,
            "SELECT o.id FROM orders o LEFT JOIN customers c ON o.customer_id = c.id AND c.tier = 1",
            "SELECT o.id FROM orders o LEFT JOIN customers c ON o.customer_id = c.id WHERE c.tier = 1",
        ),
        (
            "BUG CAUGHT: LLM rewrites NOT IN subquery to NOT EXISTS (3-valued NULL trap!)",
            schema_with_uk,
            "SELECT o.id FROM orders o WHERE o.customer_id NOT IN (SELECT b.customer_id FROM blocked b)",
            "SELECT o.id FROM orders o WHERE NOT EXISTS (SELECT 1 FROM blocked b WHERE b.customer_id = o.customer_id)",
        ),
        (
            "SAFE: Drop redundant DISTINCT with GROUP BY",
            schema_with_uk,
            "SELECT DISTINCT o.customer_id, COUNT(*) AS n FROM orders o GROUP BY o.customer_id",
            "SELECT o.customer_id, COUNT(*) AS n FROM orders o GROUP BY o.customer_id",
        ),
        (
            "BUG CAUGHT: LLM simplifies `x = 1 OR x <> 1` to TRUE (drops NULL rows!)",
            schema_with_uk,
            "SELECT o.id FROM orders o WHERE o.amount = 1 OR o.amount <> 1",
            "SELECT o.id FROM orders o",
        ),
    ]

    print("sqlprove demo — Z3 SMT bag-semantics + 3-valued NULL prover + DuckDB confirmation\n")
    for title, schema, q1, q2 in cases:
        res = prove_equivalence(q1, q2, schema, bound=3)
        print(f"=== {title} ===")
        print(f"  Status : {res.status.value} ({res.reason})")
        if res.status == ProofStatus.COUNTEREXAMPLE_FOUND:
            print(f"  DuckDB : confirmed={res.duckdb_confirmed} | Q1={res.duckdb_q1_rows} vs Q2={res.duckdb_q2_rows}")
            print(f"  Inputs : {json.dumps(res.counterexample)}")
        print()
    return 0


def _hint_for_blocked_rule(rule: str) -> str | None:
    if "eliminate_unused_left_join" in rule:
        return "If the joined key is guaranteed unique (e.g. dbt unique test), re-run with --unique <table>.<col>."
    if "eliminate_unused_inner_join_fk" in rule:
        return "If guaranteed by dbt tests, re-run with --not-null <child>.<col> --fk <child>.<col>=<parent>.<col> --unique <parent>.<col>."
    if "drop_redundant_distinct_on_unique_key" in rule:
        return "If a projected key is NOT NULL + UNIQUE, re-run with --pk <table>.<col>."
    if "not_null" in rule:
        return "If this column is guaranteed NOT NULL, re-run with --not-null <table>.<col>."
    return None


def main(argv: list[str] | None = None) -> int:
    target_choices = [t.value for t in WarehouseTarget]
    parser = argparse.ArgumentParser(prog="sqlprove", description="Proof-carrying SQL cost optimizer")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("demo", help="Run built-in Z3 + DuckDB equivalence & LLM bug-catch demo")

    check_p = sub.add_parser(
        "check",
        help="Zero-config single-query check (no schema.json or dbt project required)",
    )
    check_p.add_argument("sql", nargs="?", default=None, help="Raw SQL query string to check")
    check_p.add_argument("--file", type=Path, default=None, help="Read SQL query from a file instead of positional arg")
    check_p.add_argument(
        "--target",
        choices=target_choices,
        default=WarehouseTarget.ALL.value,
        help="Target warehouse & billing model (default: all)",
    )
    check_p.add_argument("--dialect", default=None, help="SQL dialect (defaults to --target dialect)")
    check_p.add_argument("--pk", action="append", default=[], help="Declare PRIMARY KEY (`table.col` or `table:c1,c2`)")
    check_p.add_argument("--unique", action="append", default=[], help="Declare UNIQUE key (`table.col` or `table:c1,c2`)")
    check_p.add_argument("--not-null", action="append", default=[], help="Declare NOT NULL column (`table.col`)")
    check_p.add_argument("--fk", action="append", default=[], help="Declare FOREIGN KEY (`child.col=parent.col`)")
    check_p.add_argument("--format", choices=("text", "json"), default="text", help="Output format")
    check_p.add_argument("--bound", type=int, default=2)
    _add_cost_args(check_p)

    scan_p = sub.add_parser("scan", help="Scan a raw SQL/dbt directory for optimization patterns")
    scan_p.add_argument("path", type=Path, help="Directory containing .sql files")
    scan_p.add_argument("--dialect", default="bigquery", help="SQL dialect (bigquery, snowflake, duckdb)")
    scan_p.add_argument("--models-only", action="store_true", help="Exclude macros/, tests/, snapshots/, seeds/")
    scan_p.add_argument("--json", action="store_true", help="Output JSON report")

    prove_p = sub.add_parser("prove", help="Check equivalence of two SQL queries")
    prove_p.add_argument("--q1", required=True, help="Original SQL query")
    prove_p.add_argument("--q2", required=True, help="Rewritten SQL query")
    prove_p.add_argument("--schema", required=True, type=Path, help="Path to schema JSON file")
    prove_p.add_argument(
        "--dbt-schema",
        type=Path,
        default=None,
        help="Optional dbt schema.yml file or directory to overlay unique/not_null/relationships tests",
    )
    prove_p.add_argument("--dialect", default="duckdb")
    prove_p.add_argument("--bound", type=int, default=3)

    rew_p = sub.add_parser("rewrite", help="Propose, formally verify, and target-gate cost-saving SQL rewrites")
    rew_p.add_argument("--sql", required=True, help="Input SQL query")
    rew_p.add_argument("--schema", required=True, type=Path, help="Path to schema JSON file")
    rew_p.add_argument("--dbt-schema", type=Path, default=None, help="Optional dbt schema.yml file or directory")
    rew_p.add_argument(
        "--target",
        choices=target_choices,
        default=WarehouseTarget.ALL.value,
        help="Warehouse billing target for empirical cost gating (default: all)",
    )
    rew_p.add_argument("--dialect", default=None, help="SQL dialect (defaults to --target dialect)")
    rew_p.add_argument("--bound", type=int, default=3)

    audit_p = sub.add_parser(
        "audit",
        help="Audit compiled dbt models from target/manifest.json with view unfolding, formal proofs & warehouse gating",
    )
    audit_p.add_argument(
        "path",
        type=Path,
        nargs="?",
        default=Path("."),
        help="Path to dbt target/manifest.json or dbt project root (default: .)",
    )
    audit_p.add_argument(
        "--target",
        choices=target_choices,
        default=WarehouseTarget.ALL.value,
        help="Target warehouse & billing model (bigquery-ondemand, bigquery-editions, snowflake, duckdb, all)",
    )
    audit_p.add_argument("--dialect", default=None, help="Override SQL dialect (defaults from --target or manifest)")
    audit_p.add_argument("--dbt-schema", type=Path, default=None, help="Optional extra dbt schema.yml file/dir overlay")
    audit_p.add_argument(
        "--table-stats",
        type=Path,
        default=None,
        help="Optional per-model table_stats.json for calibrated $/mo estimates (overrides dbt meta: and CLI fallbacks)",
    )
    audit_p.add_argument("--models", default=None, help="Comma-separated list of model names to audit")
    audit_p.add_argument("--no-unfold-views", action="store_true", help="Disable cross-model upstream view unfolding")
    audit_p.add_argument("--show-all", action="store_true", help="Include NEUTRAL and target-BLOCKED verified rewrites")
    audit_p.add_argument(
        "--skip-if-clean",
        action="store_true",
        help="Emit empty output (exit 0) when no reportable findings exist — prevents noisy PR comments on clean PRs",
    )
    audit_p.add_argument(
        "--format",
        choices=("text", "markdown", "github-pr", "json"),
        default="text",
        help="Output format (use github-pr for collapsible PR comments)",
    )
    audit_p.add_argument("--bound", type=int, default=2)
    _add_cost_args(audit_p)

    args = parser.parse_args(argv)

    if args.cmd == "demo":
        return _run_demo()

    if args.cmd == "check":
        sql_text = args.file.read_text(encoding="utf-8") if args.file else args.sql
        if not sql_text or not sql_text.strip():
            print("Error: provide a SQL query string or --file path.", file=sys.stderr)
            return 2
        tgt = WarehouseTarget(args.target)
        dialect = args.dialect or (tgt.default_dialect if tgt != WarehouseTarget.ALL else "duckdb")
        try:
            schema = infer_conservative_schema(
                sql_text,
                dialect=dialect,
                primary_keys=tuple(args.pk),
                unique_keys=tuple(args.unique),
                not_nulls=tuple(args.not_null),
                foreign_keys=tuple(args.fk),
            )
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2

        cost_params = _cost_params_from_args(args)
        cands = verify_rewrites_with_ctes(sql_text, schema, dialect=dialect, target=tgt, bound=args.bound)
        verified = only_verified(cands)
        recommended = only_recommended(cands)

        if args.format == "json":
            print(
                json.dumps(
                    {
                        "target": tgt.value,
                        "dialect": dialect,
                        "inferred_tables": sorted(schema.tables.keys()),
                        "proposed": len(cands),
                        "verified": len(verified),
                        "recommended": len(recommended),
                        "rewrites": [
                            {
                                "rule": c.rule,
                                "status": c.verification.status.value,
                                "rule_name": c.verification.rule_name,
                                "reason": c.verification.reason,
                                "target_decision": c.target_advice.decision.value if c.target_advice else None,
                                "expected_impact": c.target_advice.expected_impact if c.target_advice else None,
                                "estimated_monthly_usd": (
                                    est.monthly_usd_saved
                                    if (c.target_advice and (est := estimate_monthly_savings(c.target_advice, cost_params)))
                                    else None
                                ),
                                "duckdb_confirmed": c.verification.duckdb_confirmed,
                                "counterexample": c.verification.counterexample,
                                "duckdb_q1_rows": c.verification.duckdb_q1_rows,
                                "duckdb_q2_rows": c.verification.duckdb_q2_rows,
                                "rewritten_sql": c.rewritten_sql,
                            }
                            for c in cands
                        ],
                    },
                    indent=2,
                )
            )
            return 0

        print(f"sqlprove check — target={tgt.value} dialect={dialect}")
        print(f"Inferred conservative schema (nullable by default): {', '.join(sorted(schema.tables.keys())) or '(none)'}")
        if not cands:
            print("\nNo candidate rewrites matched this query.")
            return 0

        if recommended:
            print(f"\n=== VERIFIED & RECOMMENDED ({len(recommended)}) ===")
            for c in recommended:
                est = estimate_monthly_savings(c.target_advice, cost_params) if c.target_advice else None
                print(f"  [RECOMMENDED] [{c.verification.status.value}] {c.rule}")
                if c.target_advice:
                    print(f"    Impact : {c.target_advice.expected_impact}")
                if est is not None:
                    print(f"    Est. $ : {est.format_short()}")
                print(f"    Proof  : {c.verification.reason}")
                print(f"    SQL    : {c.rewritten_sql}")

        non_rec_verified = [
            c for c in verified if c.target_advice is not None and c.target_advice.decision != TargetDecision.RECOMMENDED
        ]
        if non_rec_verified:
            print(f"\n=== VERIFIED BUT GATED ON {tgt.value.upper()} ({len(non_rec_verified)}) ===")
            for c in non_rec_verified:
                assert c.target_advice is not None
                print(f"  [{c.target_advice.decision.value:11s}] [{c.verification.status.value}] {c.rule}")
                print(f"    Why    : {c.target_advice.expected_impact} — {c.target_advice.rationale}")

        unsafe = [c for c in cands if c.verification.status == ProofStatus.COUNTEREXAMPLE_FOUND]
        if unsafe:
            print(f"\n=== UNSAFE REWRITES BLOCKED BY Z3 + DUCKDB ({len(unsafe)}) ===")
            for c in unsafe:
                print(f"  [COUNTEREXAMPLE_FOUND] {c.rule}")
                print(
                    f"    DuckDB : confirmed={c.verification.duckdb_confirmed} | "
                    f"Q1={c.verification.duckdb_q1_rows} vs Q2={c.verification.duckdb_q2_rows}"
                )
                print(f"    Inputs : {json.dumps(c.verification.counterexample)}")
                hint = _hint_for_blocked_rule(c.rule)
                if hint:
                    print(f"    Hint   : {hint}")
        return 0

    if args.cmd == "scan":
        report = scan_directory(args.path, dialect=args.dialect, models_only=args.models_only)
        if args.json:
            print(json.dumps(report.to_dict(), indent=2))
        else:
            print(f"Scanned {report.total_files} SQL files ({report.parsed_files} parsed) [{report.dialect}]")
            for pat, count in report.pattern_counts.items():
                print(f"  {pat:34s} {count}")
        return 0

    if args.cmd == "prove":
        schema = Schema.from_json_file(args.schema)
        if args.dbt_schema is not None:
            schema = schema.with_dbt_constraints(load_dbt_schema_constraints(args.dbt_schema))
        res = prove_equivalence(args.q1, args.q2, schema, dialect=args.dialect, bound=args.bound)
        print(
            json.dumps(
                {
                    "status": res.status.value,
                    "rule_name": res.rule_name,
                    "bound": res.bound,
                    "reason": res.reason,
                    "duckdb_confirmed": res.duckdb_confirmed,
                    "counterexample": res.counterexample,
                    "duckdb_q1_rows": res.duckdb_q1_rows,
                    "duckdb_q2_rows": res.duckdb_q2_rows,
                },
                indent=2,
            )
        )
        return 0 if res.status in (ProofStatus.BOUNDED_VERIFIED, ProofStatus.ALGEBRAICALLY_PROVEN) else 1

    if args.cmd == "rewrite":
        tgt = WarehouseTarget(args.target)
        dialect = args.dialect or (tgt.default_dialect if tgt != WarehouseTarget.ALL else "duckdb")
        schema = Schema.from_json_file(args.schema)
        if args.dbt_schema is not None:
            schema = schema.with_dbt_constraints(load_dbt_schema_constraints(args.dbt_schema))
        cands = verify_rewrites_with_ctes(
            args.sql,
            schema,
            dialect=dialect,
            target=tgt,
            bound=args.bound,
        )
        verified = only_verified(cands)
        recommended = only_recommended(cands)
        print(
            json.dumps(
                {
                    "target": tgt.value,
                    "dialect": dialect,
                    "proposed": len(cands),
                    "verified": len(verified),
                    "recommended": len(recommended),
                    "rewrites": [
                        {
                            "rule": c.rule,
                            "status": c.verification.status.value,
                            "rule_name": c.verification.rule_name,
                            "reason": c.verification.reason,
                            "target_decision": c.target_advice.decision.value if c.target_advice else None,
                            "expected_impact": c.target_advice.expected_impact if c.target_advice else None,
                            "target_rationale": c.target_advice.rationale if c.target_advice else None,
                            "rewritten_sql": c.rewritten_sql,
                        }
                        for c in cands
                    ],
                },
                indent=2,
            )
        )
        return 0

    if args.cmd == "audit":
        model_filter = {m.strip() for m in args.models.split(",") if m.strip()} if args.models else None
        cost_params = _cost_params_from_args(args)
        try:
            report = audit_dbt_manifest(
                args.path,
                target=args.target,
                dialect=args.dialect,
                models=model_filter,
                unfold_views=not args.no_unfold_views,
                extra_dbt_schema=args.dbt_schema,
                table_stats_path=args.table_stats,
                cost_params=cost_params,
                bound=args.bound,
            )
        except (FileNotFoundError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2

        if args.skip_if_clean and not report.has_reportable_findings(show_all=args.show_all):
            return 0

        if args.format == "json":
            print(json.dumps(report.to_dict(cost_params=cost_params), indent=2))
        elif args.format == "github-pr":
            print(report.to_github_pr(show_all=args.show_all, cost_params=cost_params))
        elif args.format == "markdown":
            print(report.to_markdown(show_all=args.show_all, cost_params=cost_params))
        else:
            print(report.to_text(show_all=args.show_all, cost_params=cost_params))
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(main())
