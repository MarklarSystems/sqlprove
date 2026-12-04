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
from sqlprove.schema import ColumnSpec, Schema, TableSpec, load_dbt_schema_constraints
from sqlprove.targets import WarehouseTarget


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


def main(argv: list[str] | None = None) -> int:
    target_choices = [t.value for t in WarehouseTarget]
    parser = argparse.ArgumentParser(prog="sqlprove", description="Proof-carrying SQL cost optimizer")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("demo", help="Run built-in Z3 + DuckDB equivalence & LLM bug-catch demo")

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
    audit_p.add_argument("--models", default=None, help="Comma-separated list of model names to audit")
    audit_p.add_argument("--no-unfold-views", action="store_true", help="Disable cross-model upstream view unfolding")
    audit_p.add_argument("--show-all", action="store_true", help="Include NEUTRAL and target-BLOCKED verified rewrites")
    audit_p.add_argument("--format", choices=("text", "markdown", "json"), default="text", help="Output format")
    audit_p.add_argument("--bound", type=int, default=2)

    args = parser.parse_args(argv)

    if args.cmd == "demo":
        return _run_demo()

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
        try:
            report = audit_dbt_manifest(
                args.path,
                target=args.target,
                dialect=args.dialect,
                models=model_filter,
                unfold_views=not args.no_unfold_views,
                extra_dbt_schema=args.dbt_schema,
                bound=args.bound,
            )
        except FileNotFoundError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2

        if args.format == "json":
            print(json.dumps(report.to_dict(), indent=2))
        elif args.format == "markdown":
            print(report.to_markdown(show_all=args.show_all))
        else:
            print(report.to_text(show_all=args.show_all))
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(main())
