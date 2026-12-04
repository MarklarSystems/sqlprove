"""Scan real dbt / SQL repositories for high-cost optimization candidate patterns."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
import re
from typing import Any

import sqlglot
from sqlglot import exp

_JINJA_COMMENT_RE = re.compile(r"\{#.*?#\}", re.DOTALL)
_CONFIG_RE = re.compile(r"\{\{-?\s*config\s*\(.*?\)\s*-?\}\}", re.DOTALL)
_REF_2ARG_RE = re.compile(
    r"\{\{-?\s*ref\s*\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]+)['\"](?:\s*,.*?)?\s*\)\s*-?\}\}",
    re.DOTALL,
)
_REF_1ARG_RE = re.compile(
    r"\{\{-?\s*ref\s*\(\s*['\"]([^'\"]+)['\"](?:\s*,.*?)?\s*\)\s*-?\}\}",
    re.DOTALL,
)
_SOURCE_RE = re.compile(
    r"\{\{-?\s*source\s*\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*\)\s*-?\}\}",
    re.DOTALL,
)
_TYPE_MACRO_RE = re.compile(
    r"\{\{-?\s*(?:[a-zA-Z0-9_]+\.)?type_(string|int|bigint|float|numeric|boolean|timestamp|date)\s*\([^)]*\)\s*-?\}\}",
    re.IGNORECASE,
)
_STAR_MACRO_RE = re.compile(
    r"\{\{-?\s*(?:[a-zA-Z0-9_]+\.)?(?:star|fill_staging_columns)\s*\(.*?\)\s*-?\}\}",
    re.DOTALL | re.IGNORECASE,
)
_JINJA_BLOCK_RE = re.compile(r"\{%.*?%\}", re.DOTALL)
_JINJA_EXPR_RE = re.compile(r"\{\{.*?\}\}", re.DOTALL)
_IF_TAG_RE = re.compile(r"\{%-?\s*(if|elif|else|endif)\b.*?-%\}|\{%\s*(if|elif|else|endif)\b.*?%\}", re.DOTALL)

_TYPE_MAP = {
    "string": "STRING",
    "int": "INT64",
    "bigint": "INT64",
    "float": "FLOAT64",
    "numeric": "NUMERIC",
    "boolean": "BOOL",
    "timestamp": "TIMESTAMP",
    "date": "DATE",
}

_EXCLUDED_DIR_PARTS = {
    "macros",
    "tests",
    "test",
    "integration_tests",
    "integration_test_project",
    "snapshots",
    "seeds",
}


def _strip_jinja_else_branches(text: str) -> str:
    """Keep only the primary `if` branch of Jinja if/elif/else/endif blocks for AST scanning.

    NOTE: This is strictly for static corpus pattern discovery, never for formal verification.
    """
    out: list[str] = []
    pos = 0
    # Stack entries: True if we are currently emitting tokens at this nesting level.
    stack: list[bool] = []
    for match in _IF_TAG_RE.finditer(text):
        start, end = match.span()
        emitting = all(stack) if stack else True
        if emitting:
            out.append(text[pos:start])
        tag = (match.group(1) or match.group(2) or "").lower()
        if tag == "if":
            stack.append(True)
        elif tag in ("elif", "else"):
            if stack:
                stack[-1] = False
        elif tag == "endif":
            if stack:
                stack.pop()
        pos = end
    if all(stack) if stack else True:
        out.append(text[pos:])
    return "".join(out)


def preprocess_dbt_sql(sql: str) -> str:
    """Convert common dbt Jinja macros into valid SQL placeholders for corpus scanning."""
    cleaned = _JINJA_COMMENT_RE.sub(" ", sql)
    cleaned = _CONFIG_RE.sub(" ", cleaned)
    cleaned = _strip_jinja_else_branches(cleaned)
    cleaned = _REF_2ARG_RE.sub(lambda m: f"__dbt_ref_{m.group(1)}__{m.group(2)}", cleaned)
    cleaned = _REF_1ARG_RE.sub(lambda m: f"__dbt_ref_{m.group(1)}", cleaned)
    cleaned = _SOURCE_RE.sub(lambda m: f"__dbt_src_{m.group(1)}_{m.group(2)}", cleaned)
    cleaned = _TYPE_MACRO_RE.sub(lambda m: _TYPE_MAP.get(m.group(1).lower(), "STRING"), cleaned)
    cleaned = _STAR_MACRO_RE.sub(" * ", cleaned)
    if "{%" in cleaned or "{{" in cleaned:
        cleaned = _JINJA_BLOCK_RE.sub(" ", cleaned)
        cleaned = _JINJA_EXPR_RE.sub(" __dbt_expr ", cleaned)
    return cleaned.strip()


@dataclass
class FileFinding:
    path: str
    parsed: bool
    dialect_used: str | None = None
    patterns: list[str] = field(default_factory=list)
    parse_error: str | None = None


@dataclass
class ScanReport:
    root: str
    dialect: str
    total_files: int
    parsed_files: int
    pattern_counts: dict[str, int]
    findings: list[FileFinding]

    def to_dict(self) -> dict[str, Any]:
        return {
            "root": self.root,
            "dialect": self.dialect,
            "total_files": self.total_files,
            "parsed_files": self.parsed_files,
            "pattern_counts": self.pattern_counts,
            "findings": [
                {
                    "path": f.path,
                    "parsed": f.parsed,
                    "dialect_used": f.dialect_used,
                    "patterns": f.patterns,
                    "parse_error": f.parse_error,
                }
                for f in self.findings
                if f.patterns or not f.parsed
            ],
        }


def _extract_table_alias(node: exp.Expression) -> str:
    if isinstance(node, exp.Table):
        return (node.alias or node.name or "").lower()
    if hasattr(node, "alias") and node.alias:
        return str(node.alias).lower()
    return ""


def _is_null_rejecting_on_alias(where_expr: exp.Expression, rhs_alias: str) -> bool:
    """Heuristically detect simple top-level conjuncts in WHERE that reject NULL rhs rows."""
    # Decompose top-level AND conjuncts.
    conjuncts: list[exp.Expression] = []
    stack = [where_expr]
    while stack:
        cur = stack.pop()
        if isinstance(cur, exp.Paren):
            stack.append(cur.this)
        elif isinstance(cur, exp.And):
            stack.append(cur.this)
            stack.append(cur.expression)
        else:
            conjuncts.append(cur)

    for conj in conjuncts:
        # Reject OR/NOT (could be IS NULL or OR rhs.x IS NULL)
        if isinstance(conj, exp.Or):
            continue
        if isinstance(conj, exp.Not) and isinstance(conj.this, exp.Is) and isinstance(conj.this.expression, exp.Null):
            cols = [c for c in conj.this.this.find_all(exp.Column) if c.table and c.table.lower() == rhs_alias]
            if cols and not list(conj.this.this.find_all(exp.Coalesce)):
                return True
        if isinstance(conj, (exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE, exp.Like, exp.ILike, exp.In)):
            # If the comparison directly compares a column of rhs_alias (not wrapped in COALESCE/CASE)
            lhs = conj.this
            if isinstance(lhs, exp.Column) and lhs.table and lhs.table.lower() == rhs_alias:
                return True
    return False


def _has_row_number_window(node: exp.Expression) -> bool:
    for win in node.find_all(exp.Window):
        if isinstance(win.this, exp.RowNumber):
            return True
    return False


def _is_function_wrapped_column(expr: exp.Expression) -> bool:
    """Detect f(col) inside a predicate (e.g., DATE(ts), LOWER(s), CAST(ts AS DATE))."""
    if isinstance(expr, (exp.Column, exp.Literal, exp.Null, exp.Boolean, exp.Coalesce)):
        return False
    if isinstance(expr, exp.Paren):
        return _is_function_wrapped_column(expr.this)
    if isinstance(expr, (exp.Func, exp.Cast, exp.TryCast)):
        return any(True for _ in expr.find_all(exp.Column))
    return False


def analyze_sql_ast(ast: exp.Expression) -> list[str]:
    """Flag candidate cost-optimization patterns in a parsed SQL AST."""
    patterns: set[str] = set()

    # 1. Repeated scans of the same base table or repeated references to the same CTE.
    table_counts = Counter(
        t.name.lower()
        for t in ast.find_all(exp.Table)
        if t.name and t.name.lower() != "__dbt_expr"
    )
    cte_map: dict[str, exp.CTE] = {
        cte.alias.lower(): cte for cte in ast.find_all(exp.CTE) if cte.alias
    }
    cte_names = set(cte_map.keys())

    repeated_base = [t for t, c in table_counts.items() if c >= 2 and t not in cte_names]
    if repeated_base:
        patterns.add("repeated_base_table_scan")

    repeated_ctes = [t for t, c in table_counts.items() if c >= 2 and t in cte_names]
    if repeated_ctes:
        patterns.add("repeated_cte_reference")

    # Classify CTE contents for downstream outer-filter / window-dedup checks.
    cte_has_window = {name: _has_row_number_window(cte.this) or bool(list(cte.this.find_all(exp.Window))) for name, cte in cte_map.items()}
    cte_has_row_number = {name: _has_row_number_window(cte.this) for name, cte in cte_map.items()}
    cte_has_union = {name: bool(list(cte.this.find_all(exp.Union))) for name, cte in cte_map.items()}
    cte_has_group = {name: any(s.args.get("group") is not None for s in cte.this.find_all(exp.Select)) for name, cte in cte_map.items()}

    for sel in ast.find_all(exp.Select):
        has_distinct = bool(sel.args.get("distinct"))
        has_group = sel.args.get("group") is not None
        if has_distinct:
            patterns.add("select_distinct")
        if has_distinct and has_group:
            patterns.add("distinct_with_group_by")

        has_star = any(
            isinstance(e, exp.Star) or (isinstance(e, exp.Column) and isinstance(e.this, exp.Star))
            for e in sel.expressions
        )
        if has_star:
            patterns.add("select_star")

        qualify = sel.args.get("qualify")
        if qualify is not None:
            patterns.add("qualify_clause")
            if _has_row_number_window(qualify) or _has_row_number_window(sel):
                patterns.add("row_number_dedup")

        # Inspect WHERE clause patterns.
        where = sel.args.get("where")
        if where is not None:
            w_expr = where.this
            if list(w_expr.find_all(exp.Or)):
                patterns.add("or_predicate_in_where")
            if list(w_expr.find_all(exp.Coalesce)):
                patterns.add("coalesce_in_where")

            # Function-wrapped column comparisons in WHERE (e.g. DATE(ts) = ..., LOWER(x) = ...).
            for cmp in w_expr.find_all((exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE, exp.Between, exp.In)):
                lhs = cmp.this
                if lhs is not None and _is_function_wrapped_column(lhs):
                    patterns.add("function_wrapped_filter_col")
                    break

            # Outer filter over CTE / subquery / UNION / Window.
            from_clause = sel.args.get("from_")
            from_targets: list[exp.Expression] = []
            if from_clause is not None and from_clause.this is not None:
                from_targets.append(from_clause.this)
            for j in sel.args.get("joins") or []:
                if j.this is not None:
                    from_targets.append(j.this)

            for target in from_targets:
                if isinstance(target, exp.Table) and target.name.lower() in cte_map:
                    cname = target.name.lower()
                    patterns.add("outer_filter_over_cte")
                    if cte_has_union.get(cname):
                        patterns.add("outer_filter_over_union")
                    if cte_has_window.get(cname):
                        patterns.add("outer_filter_over_window")
                    if cte_has_row_number.get(cname):
                        # Heuristic: filtering on = 1 after a ROW_NUMBER() CTE
                        for eq in w_expr.find_all(exp.EQ):
                            if (isinstance(eq.expression, exp.Literal) and str(eq.expression.this) == "1") or (
                                isinstance(eq.this, exp.Literal) and str(eq.this.this) == "1"
                            ):
                                patterns.add("row_number_dedup")
                    if cte_has_group.get(cname):
                        patterns.add("outer_filter_over_group_by")
                elif isinstance(target, exp.Subquery):
                    patterns.add("outer_filter_over_subquery")
                    if list(target.this.find_all(exp.Union)):
                        patterns.add("outer_filter_over_union")
                    if list(target.this.find_all(exp.Window)):
                        patterns.add("outer_filter_over_window")
                    if _has_row_number_window(target.this):
                        for eq in w_expr.find_all(exp.EQ):
                            if isinstance(eq.expression, exp.Literal) and str(eq.expression.this) == "1":
                                patterns.add("row_number_dedup")

        # Inspect JOINs.
        joins = sel.args.get("joins") or []
        if joins:
            # Collect all column references outside each join's own ON clause.
            non_join_parts = [
                *sel.expressions,
                sel.args.get("where"),
                sel.args.get("group"),
                sel.args.get("having"),
                sel.args.get("qualify"),
                sel.args.get("order"),
            ]
            non_join_cols = [
                c for part in non_join_parts if part is not None for c in part.find_all(exp.Column)
            ]
            has_unqualified_col = any(not c.table for c in non_join_cols if not isinstance(c.this, exp.Star))
            referenced_outside_joins = {c.table.lower() for c in non_join_cols if c.table}

            for idx, join in enumerate(joins):
                on_expr = join.args.get("on")
                if on_expr is not None and list(on_expr.find_all(exp.Coalesce)):
                    patterns.add("coalesce_in_join_on")

                if (join.side or "").upper() == "LEFT":
                    patterns.add("left_join_present")
                    rhs_alias = _extract_table_alias(join.this)
                    if not rhs_alias:
                        continue

                    # Check if any OTHER join's ON clause references rhs_alias.
                    other_join_refs = {
                        c.table.lower()
                        for j_idx, other_j in enumerate(joins)
                        if j_idx != idx and other_j.args.get("on") is not None
                        for c in other_j.args["on"].find_all(exp.Column)
                        if c.table
                    }
                    all_refs = referenced_outside_joins | other_join_refs

                    if where is not None and _is_null_rejecting_on_alias(where.this, rhs_alias):
                        patterns.add("left_join_null_rejected_in_where")

                    if rhs_alias not in all_refs and not has_star:
                        patterns.add("potentially_unused_left_join")
                        if not has_unqualified_col:
                            patterns.add("unused_left_join_strict")

    for u in ast.find_all(exp.Union):
        patterns.add("union_branch")
        if u.args.get("distinct", True):
            patterns.add("union_distinct")
        else:
            patterns.add("union_all")

    if list(ast.find_all(exp.Window)):
        patterns.add("window_function")

    for node in ast.find_all(exp.In):
        if node.args.get("query") is not None:
            patterns.add("in_subquery")
            if isinstance(node.parent, exp.Not):
                patterns.add("not_in_subquery")

    return sorted(patterns)


def _should_skip_file(rel_parts: tuple[str, ...], models_only: bool) -> bool:
    if not models_only:
        return False
    lower_parts = [p.lower() for p in rel_parts]
    if any(p in _EXCLUDED_DIR_PARTS for p in lower_parts):
        return True
    return False


def _parse_with_fallback(cleaned: str, primary_dialect: str, fallback_dialects: tuple[str, ...]) -> tuple[exp.Expression, str]:
    dialects = [primary_dialect] + [d for d in fallback_dialects if d != primary_dialect]
    last_exc: Exception | None = None
    for d in dialects:
        try:
            ast = sqlglot.parse_one(cleaned, read=d)
            if isinstance(ast, exp.Command):
                last_exc = ValueError(f"Parsed as opaque Command under dialect={d}")
                continue
            return ast, d
        except Exception as exc:
            last_exc = exc
    assert last_exc is not None
    raise last_exc


def scan_directory(
    root: str | Path,
    *,
    dialect: str = "bigquery",
    models_only: bool = False,
    fallback_dialects: tuple[str, ...] = ("snowflake", "duckdb"),
) -> ScanReport:
    root_path = Path(root)
    sql_files = [
        p
        for p in sorted(root_path.rglob("*.sql"))
        if not _should_skip_file(p.relative_to(root_path).parts, models_only)
    ]
    findings: list[FileFinding] = []
    counts: Counter[str] = Counter()
    parsed_files = 0

    for path in sql_files:
        raw = path.read_text(errors="replace")
        cleaned = preprocess_dbt_sql(raw)
        if not cleaned:
            continue
        try:
            ast, used_dialect = _parse_with_fallback(cleaned, dialect, fallback_dialects)
            pats = analyze_sql_ast(ast)
            parsed_files += 1
            counts.update(pats)
            findings.append(
                FileFinding(
                    path=str(path.relative_to(root_path)),
                    parsed=True,
                    dialect_used=used_dialect,
                    patterns=pats,
                )
            )
        except Exception as exc:
            findings.append(
                FileFinding(
                    path=str(path.relative_to(root_path)),
                    parsed=False,
                    parse_error=str(exc)[:180],
                )
            )

    return ScanReport(
        root=str(root_path),
        dialect=dialect,
        total_files=len(sql_files),
        parsed_files=parsed_files,
        pattern_counts=dict(counts.most_common()),
        findings=findings,
    )
