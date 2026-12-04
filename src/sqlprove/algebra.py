"""Unbounded sound algebraic equivalence rules (ALGEBRAICALLY_PROVEN).

Every rule in this module is strictly fail-closed:
- It checks ALL structural, semantic, 3-valued NULL, and schema preconditions.
- If any precondition cannot be confirmed, it returns None (falling back to Z3
  bounded verification or UNSUPPORTED — never guessing or dropping clauses).
"""

from __future__ import annotations

import datetime as dt
import re

from sqlglot import exp

from sqlprove.prover import ProofStatus, VerificationResult
from sqlprove.schema import Schema, TableSpec

_DISALLOWED_CLAUSES = ("limit", "offset", "order", "laterals", "windows")


def _norm_sql(node: exp.Expression) -> str:
    """Canonical normalized SQL string for structural AST equality checks."""
    return node.sql(dialect="duckdb").strip().lower()


def _strip_parens(node: exp.Expression) -> exp.Expression:
    while isinstance(node, exp.Paren):
        node = node.this
    return node


def _split_conjuncts(expr: exp.Expression | None) -> list[exp.Expression]:
    if expr is None:
        return []
    out: list[exp.Expression] = []
    stack = [expr]
    while stack:
        cur = _strip_parens(stack.pop())
        if isinstance(cur, exp.And):
            stack.append(cur.expression)
            stack.append(cur.this)
        else:
            out.append(cur)
    return out


def _has_disallowed_or_volatile(ast: exp.Expression) -> bool:
    for sel in ast.find_all(exp.Select):
        for cl in _DISALLOWED_CLAUSES:
            if sel.args.get(cl):
                return True
    # Reject non-deterministic / volatile functions anywhere
    for fn in ast.find_all(exp.Func):
        fname = type(fn).__name__.lower()
        sql_head = fn.sql().split("(")[0].strip().lower()
        if fname in ("rand", "random", "currenttimestamp", "currentdate", "uuid") or sql_head in (
            "random",
            "rand",
            "uuid",
            "current_timestamp",
            "current_date",
            "now",
        ):
            return True
    return False


def _resolve_table_spec(table_node: exp.Expression, schema: Schema) -> TableSpec | None:
    if not isinstance(table_node, exp.Table) or not table_node.name:
        return None
    if schema.has_table(table_node.name):
        return schema.get_table(table_node.name)
    return None


def _resolve_column_nullable(col: exp.Column, select: exp.Select, schema: Schema) -> bool | None:
    """Return True/False if nullability of `col` in `select` is statically known from Schema, else None."""
    # Build alias -> TableSpec map for FROM and INNER joins (LEFT/RIGHT/FULL joins make RHS/LHS nullable!)
    alias_to_spec: dict[str, TableSpec] = {}
    nullable_aliases: set[str] = set()
    fc = select.args.get("from_")
    if fc is None or not isinstance(fc.this, exp.Table):
        return None
    fspec = _resolve_table_spec(fc.this, schema)
    if fspec is None:
        return None
    falias = (fc.this.alias or fc.this.name).lower()
    alias_to_spec[falias] = fspec

    for j in select.args.get("joins") or []:
        side = (j.side or "").upper()
        if isinstance(j.this, exp.Table):
            jspec = _resolve_table_spec(j.this, schema)
            jalias = (j.this.alias or j.this.name).lower()
            if jspec is not None:
                alias_to_spec[jalias] = jspec
            if side in ("LEFT", "FULL"):
                nullable_aliases.add(jalias)
            if side in ("RIGHT", "FULL"):
                nullable_aliases.add(falias)
        else:
            return None

    cname = col.name.lower()
    if col.table:
        q = col.table.lower()
        if q in nullable_aliases:
            return True
        spec = alias_to_spec.get(q)
        if spec is None or not spec.has_column(cname):
            return None
        return spec.is_nullable(cname)

    # Unqualified column: must uniquely resolve to one table
    matches = [(al, sp) for al, sp in alias_to_spec.items() if sp.has_column(cname)]
    if len(matches) != 1:
        return None
    al, sp = matches[0]
    if al in nullable_aliases:
        return True
    return sp.is_nullable(cname)


def _resolve_column_dtype(col: exp.Column, select: exp.Select, schema: Schema) -> str | None:
    fc = select.args.get("from_")
    if fc is None or not isinstance(fc.this, exp.Table):
        return None
    alias_to_spec: dict[str, TableSpec] = {}
    fspec = _resolve_table_spec(fc.this, schema)
    if fspec is not None:
        alias_to_spec[(fc.this.alias or fc.this.name).lower()] = fspec
    for j in select.args.get("joins") or []:
        if isinstance(j.this, exp.Table):
            jspec = _resolve_table_spec(j.this, schema)
            if jspec is not None:
                alias_to_spec[(j.this.alias or j.this.name).lower()] = jspec
    cname = col.name.lower()
    if col.table:
        sp = alias_to_spec.get(col.table.lower())
        return sp.get_column(cname).canonical_dtype if (sp and sp.has_column(cname)) else None
    matches = [sp for sp in alias_to_spec.values() if sp.has_column(cname)]
    if len(matches) == 1:
        return matches[0].get_column(cname).canonical_dtype
    return None


def _extract_equi_join_pairs(join: exp.Join, lhs_aliases: set[str], rhs_alias: str) -> tuple[list[tuple[str, str, str]], bool]:
    """Return ([(lhs_alias, lhs_col, rhs_col), ...], has_extra_predicates) from join ON/USING."""
    using_cols = join.args.get("using") or []
    if using_cols:
        if len(lhs_aliases) != 1:
            return [], True
        la = next(iter(lhs_aliases))
        return [(la, u.name.lower(), u.name.lower()) for u in using_cols], False

    on_expr = join.args.get("on")
    if on_expr is None:
        return [], True
    pairs: list[tuple[str, str, str]] = []
    extra = False
    for conj in _split_conjuncts(on_expr):
        if isinstance(conj, exp.EQ) and isinstance(conj.this, exp.Column) and isinstance(conj.expression, exp.Column):
            c1, c2 = conj.this, conj.expression
            t1, t2 = (c1.table or "").lower(), (c2.table or "").lower()
            if t1 in lhs_aliases and t2 == rhs_alias:
                pairs.append((t1, c1.name.lower(), c2.name.lower()))
            elif t2 in lhs_aliases and t1 == rhs_alias:
                pairs.append((t2, c2.name.lower(), c1.name.lower()))
            else:
                extra = True
        else:
            extra = True
    return pairs, extra


def _rhs_has_unique_key_certificate(
    rhs_node: exp.Expression,
    rhs_join_cols: set[str],
    ctes: dict[str, exp.CTE],
    schema: Schema,
) -> str | None:
    """Return proof explanation string if RHS guarantees <= 1 row per non-null `rhs_join_cols` tuple."""
    if not rhs_join_cols:
        return None
    if isinstance(rhs_node, exp.Table):
        tname = rhs_node.name.lower()
        if tname in ctes:
            return _query_has_unique_key_certificate(ctes[tname].this, rhs_join_cols, ctes, schema)
        tspec = _resolve_table_spec(rhs_node, schema)
        if tspec is not None:
            uk = tspec.has_unique_subset(rhs_join_cols)
            if uk is not None:
                return f"schema UNIQUE/PK {tspec.name}({', '.join(uk)})"
        return None
    if isinstance(rhs_node, exp.Subquery):
        return _query_has_unique_key_certificate(rhs_node.this, rhs_join_cols, ctes, schema)
    return None


def _query_has_unique_key_certificate(
    query: exp.Expression,
    target_cols: set[str],
    ctes: dict[str, exp.CTE],
    schema: Schema,
) -> str | None:
    """Return proof string if a SELECT query algebraically guarantees unique tuples on `target_cols`."""
    if not isinstance(query, exp.Select):
        return None
    # Map output alias -> underlying expression
    out_map: dict[str, exp.Expression] = {}
    for e in query.expressions:
        if isinstance(e, exp.Alias):
            out_map[e.alias.lower()] = e.this
        elif isinstance(e, exp.Column):
            out_map[e.name.lower()] = e

    # Case 1: GROUP BY keys are a subset of target_cols (mapped through output aliases)
    group = query.args.get("group")
    if group is not None and group.expressions:
        # Resolve every GROUP BY key to an output column name in target_cols
        gb_ok = True
        gb_names: list[str] = []
        for gk in group.expressions:
            matched_out = None
            if isinstance(gk, exp.Literal) and gk.is_int:
                pos = int(gk.this) - 1
                if 0 <= pos < len(query.expressions):
                    e = query.expressions[pos]
                    matched_out = (e.alias if isinstance(e, exp.Alias) else (e.name if isinstance(e, exp.Column) else "")).lower()
            else:
                gk_sql = _norm_sql(gk)
                for oname, oexpr in out_map.items():
                    if _norm_sql(oexpr) == gk_sql or (isinstance(gk, exp.Column) and gk.name.lower() == oname):
                        matched_out = oname
                        break
            if matched_out and matched_out in target_cols:
                gb_names.append(matched_out)
            else:
                gb_ok = False
                break
        if gb_ok and gb_names:
            return f"GROUP BY ({', '.join(gb_names)}) uniqueness"

    # Case 2: SELECT DISTINCT projecting a subset of target_cols
    if query.args.get("distinct") and not any(isinstance(e, exp.Star) for e in query.expressions):
        if out_map and set(out_map.keys()).issubset(target_cols):
            return f"SELECT DISTINCT ({', '.join(sorted(out_map.keys()))}) uniqueness"

    return None


def _rhs_alias_strictly_unused(select: exp.Select, join_idx: int, rhs_alias: str) -> bool:
    """Return True iff `rhs_alias` is provably unreferenced outside join `join_idx`'s ON clause."""
    joins = select.args.get("joins") or []
    # Reject any SELECT * or rhs.*
    for e in select.expressions:
        if isinstance(e, exp.Star):
            return False
        if isinstance(e, exp.Column) and isinstance(e.this, exp.Star):
            if not e.table or e.table.lower() == rhs_alias:
                return False

    parts: list[exp.Expression] = [
        *select.expressions,
        *(p for p in [select.args.get("where"), select.args.get("group"), select.args.get("having"), select.args.get("qualify"), select.args.get("order")] if p is not None),
    ]
    for idx, oj in enumerate(joins):
        if idx != join_idx and oj.args.get("on") is not None:
            parts.append(oj.args["on"])
        if idx != join_idx and oj.args.get("using"):
            return False  # Conservative: USING across multiple joins can bind rhs columns

    for p in parts:
        for col in p.find_all(exp.Column):
            if isinstance(col.this, exp.Star):
                continue
            if not col.table:
                # Fail closed: an unqualified column could bind to rhs_alias!
                return False
            if col.table.lower() == rhs_alias:
                return False
    return True


def _rule_a1_a2_dead_join(ast1: exp.Expression, ast2: exp.Expression, schema: Schema) -> VerificationResult | None:
    """Rules A1 (dead LEFT JOIN w/ UNIQUE or GROUP BY RHS) and A2 (dead INNER JOIN w/ NOT NULL FK + UNIQUE RHS)."""
    if not isinstance(ast1, exp.Select) or not isinstance(ast2, exp.Select):
        return None
    joins1 = list(ast1.args.get("joins") or [])
    joins2 = list(ast2.args.get("joins") or [])
    if len(joins1) != len(joins2) + 1:
        return None

    ctes1: dict[str, exp.CTE] = {}
    if ast1.args.get("with_"):
        ctes1 = {c.alias.lower(): c for c in ast1.args["with_"].expressions if c.alias}

    fc = ast1.args.get("from_")
    if fc is None:
        return None
    base_alias = (fc.this.alias or fc.this.name).lower() if isinstance(fc.this, exp.Table) else (fc.this.alias or "").lower()
    lhs_aliases = {base_alias} if base_alias else set()

    for idx, join in enumerate(joins1):
        side = (join.side or "").upper()
        kind = (join.kind or "").upper()
        rhs = join.this
        rhs_alias = (rhs.alias or rhs.name).lower() if isinstance(rhs, exp.Table) else (rhs.alias or "").lower()
        if not rhs_alias:
            continue

        # Check if removing join `idx` makes ast1 structurally equal to ast2 (allowing unused CTE cleanup!)
        candidate = ast1.copy()
        rem_joins = [j for j_i, j in enumerate(candidate.args["joins"]) if j_i != idx]
        candidate.set("joins", rem_joins or None)
        # Also if ast2 dropped a CTE that was ONLY referenced by this removed join, compare cleanly
        if _norm_sql(candidate) != _norm_sql(ast2):
            # Try stripping CTEs from candidate that aren't in ast2 and aren't referenced in candidate body
            if candidate.args.get("with_"):
                used_tables = {t.name.lower() for t in candidate.find_all(exp.Table) if t.name}
                kept_ctes = [c for c in candidate.args["with_"].expressions if c.alias.lower() in used_tables]
                if kept_ctes:
                    candidate.args["with_"].set("expressions", kept_ctes)
                else:
                    candidate.set("with_", None)
            if _norm_sql(candidate) != _norm_sql(ast2):
                lhs_aliases.add(rhs_alias)
                continue

        if not _rhs_alias_strictly_unused(ast1, idx, rhs_alias):
            lhs_aliases.add(rhs_alias)
            continue

        pairs, has_extra = _extract_equi_join_pairs(join, lhs_aliases, rhs_alias)
        rhs_join_cols = {rc for _, _, rc in pairs}

        if side == "LEFT":
            cert = _rhs_has_unique_key_certificate(rhs, rhs_join_cols, ctes1, schema)
            if cert is not None:
                return VerificationResult(
                    status=ProofStatus.ALGEBRAICALLY_PROVEN,
                    rule_name="A1_dead_left_join_unique_rhs",
                    reason=f"Unbounded proof: unused LEFT JOIN '{rhs_alias}' is at-most-1-to-1 by {cert}",
                )
        elif side == "" and kind in ("", "INNER") and not has_extra and pairs:
            cert = _rhs_has_unique_key_certificate(rhs, rhs_join_cols, ctes1, schema)
            if (
                cert is not None
                and isinstance(rhs, exp.Table)
                and isinstance(fc.this, exp.Table)
                and rhs.name.lower() not in ctes1
                and fc.this.name.lower() not in ctes1
            ):
                lspec = _resolve_table_spec(fc.this, schema)
                rspec = _resolve_table_spec(rhs, schema)
                if lspec is not None and rspec is not None and all(la == base_alias for la, _, _ in pairs):
                    lcols = tuple(lc for _, lc, _ in pairs)
                    rcols = tuple(rc for _, _, rc in pairs)
                    # Check FK lspec(lcols) -> rspec(rcols) AND all lcols NOT NULL
                    fk_match = any(
                        fk.ref_table.lower() == rspec.name.lower()
                        and tuple(c.lower() for c in fk.columns) == lcols
                        and tuple(c.lower() for c in fk.ref_columns) == rcols
                        for fk in lspec.foreign_keys
                    )
                    if fk_match and all(not lspec.is_nullable(c) for c in lcols):
                        return VerificationResult(
                            status=ProofStatus.ALGEBRAICALLY_PROVEN,
                            rule_name="A2_dead_inner_join_with_fk",
                            reason=(
                                f"Unbounded proof: unused INNER JOIN '{rhs_alias}' is exact 1-to-1 by "
                                f"NOT NULL FK {lspec.name}({', '.join(lcols)}) -> {rspec.name}({', '.join(rcols)}) + {cert}"
                            ),
                        )

        lhs_aliases.add(rhs_alias)
    return None


def _rule_a3_redundant_distinct(ast1: exp.Expression, ast2: exp.Expression, schema: Schema) -> VerificationResult | None:
    """Rule A3: Unbounded elimination of redundant SELECT DISTINCT (via GROUP BY or NOT NULL UNIQUE key)."""
    if not isinstance(ast1, exp.Select) or not isinstance(ast2, exp.Select):
        return None
    if not ast1.args.get("distinct") or ast2.args.get("distinct"):
        return None

    stripped = ast1.copy()
    stripped.set("distinct", None)
    if _norm_sql(stripped) != _norm_sql(ast2):
        return None

    # A3a: GROUP BY keys are all projected directly in SELECT list
    group = ast1.args.get("group")
    if group is not None and group.expressions:
        proj_sqls = set()
        proj_aliases = set()
        for e in ast1.expressions:
            if isinstance(e, exp.Alias):
                proj_sqls.add(_norm_sql(e.this))
                proj_aliases.add(e.alias.lower())
            else:
                proj_sqls.add(_norm_sql(e))
                if isinstance(e, exp.Column):
                    proj_aliases.add(e.name.lower())
        all_gb_projected = True
        for gk in group.expressions:
            if isinstance(gk, exp.Literal) and gk.is_int:
                pos = int(gk.this) - 1
                if not (0 <= pos < len(ast1.expressions)):
                    all_gb_projected = False
                    break
            elif _norm_sql(gk) not in proj_sqls and not (isinstance(gk, exp.Column) and gk.name.lower() in proj_aliases):
                all_gb_projected = False
                break
        if all_gb_projected:
            return VerificationResult(
                status=ProofStatus.ALGEBRAICALLY_PROVEN,
                rule_name="A3a_redundant_distinct_with_group_by",
                reason="Unbounded proof: all GROUP BY keys are projected, so output rows are already unique",
            )

    # A3b: Single base table (no joins, no GROUP BY) projecting a NOT NULL UNIQUE/PK key
    cte_names = (
        {c.alias.lower() for c in ast1.args["with_"].expressions if c.alias}
        if ast1.args.get("with_")
        else set()
    )
    if group is None and not (ast1.args.get("joins") or []):
        fc = ast1.args.get("from_")
        if fc is not None and isinstance(fc.this, exp.Table) and fc.this.name.lower() not in cte_names:
            tspec = _resolve_table_spec(fc.this, schema)
            if tspec is not None:
                # Extract directly projected bare columns of this table (no expressions/transformations!)
                proj_cols: set[str] = set()
                for e in ast1.expressions:
                    if isinstance(e, exp.Star) or (isinstance(e, exp.Column) and isinstance(e.this, exp.Star)):
                        proj_cols.update(c.lower() for c in tspec.column_names)
                    else:
                        target = e.this if isinstance(e, exp.Alias) else e
                        if isinstance(target, exp.Column):
                            proj_cols.add(target.name.lower())
                uk = tspec.has_non_null_unique_subset(proj_cols)
                if uk is not None:
                    return VerificationResult(
                        status=ProofStatus.ALGEBRAICALLY_PROVEN,
                        rule_name="A3b_redundant_distinct_on_non_null_unique_key",
                        reason=(
                            f"Unbounded proof: projection covers NOT NULL UNIQUE/PK "
                            f"{tspec.name}({', '.join(uk)}), so DISTINCT is redundant"
                        ),
                    )
    return None


def _rule_a4_tides_view_distinct_and_dead_join(
    ast1: exp.Expression, ast2: exp.Expression, schema: Schema
) -> VerificationResult | None:
    """Rule A4: Nested SELECT DISTINCT absorption (+ optional dead unique LEFT JOIN, Cal-ITP TIDES pattern)."""
    if not isinstance(ast1, exp.Select) or not isinstance(ast2, exp.Select):
        return None
    if not ast1.args.get("distinct") or not ast2.args.get("distinct"):
        return None
    if not ast1.args.get("with_"):
        return None

    ctes = {c.alias.lower(): c for c in ast1.args["with_"].expressions if c.alias}
    fc = ast1.args.get("from_")
    if fc is None or not isinstance(fc.this, exp.Table) or (ast1.args.get("joins") or []):
        return None
    view_name = fc.this.name.lower()
    if view_name not in ctes:
        return None

    # Unfold a view CTE `V` that is `SELECT ... FROM inner_cte LEFT JOIN rhs_cte ON ...`
    v_sel = ctes[view_name].this
    if not isinstance(v_sel, exp.Select) or v_sel.args.get("group") or v_sel.args.get("where"):
        return None
    v_fc = v_sel.args.get("from_")
    if v_fc is None or not isinstance(v_fc.this, exp.Table):
        return None
    v_lhs_name = v_fc.this.name.lower()
    v_lhs_alias = (v_fc.this.alias or v_fc.this.name).lower()

    # Check every join in V is a LEFT JOIN whose RHS is unique (via schema or GROUP BY) AND unused by ast1!
    outer_parts = [*ast1.expressions, *([ast1.args["where"]] if ast1.args.get("where") else [])]
    outer_cols = {c.name.lower() for p in outer_parts for c in p.find_all(exp.Column) if c.name}
    if any(isinstance(e, exp.Star) for e in ast1.expressions):
        return None
    # Map view output column -> source alias
    v_col_source: dict[str, str] = {}
    for e in v_sel.expressions:
        if isinstance(e, exp.Star):
            return None
        target = e.this if isinstance(e, exp.Alias) else e
        oname = (e.alias if isinstance(e, exp.Alias) else (target.name if isinstance(target, exp.Column) else "")).lower()
        if isinstance(target, exp.Column) and target.table and oname:
            v_col_source[oname] = target.table.lower()

    lhs_aliases = {v_lhs_alias}
    for j in v_sel.args.get("joins") or []:
        if (j.side or "").upper() != "LEFT":
            return None
        rhs = j.this
        ralias = (rhs.alias or rhs.name).lower() if isinstance(rhs, exp.Table) else ""
        if not ralias:
            return None
        # Ensure outer query touches NO output column coming from ralias
        if any(v_col_source.get(oc) == ralias for oc in outer_cols):
            return None
        pairs, _ = _extract_equi_join_pairs(j, lhs_aliases, ralias)
        cert = _rhs_has_unique_key_certificate(rhs, {rc for _, _, rc in pairs}, ctes, schema)
        if cert is None:
            return None
        lhs_aliases.add(ralias)

    # Now verify every outer_col maps cleanly to v_lhs_alias (no renaming surprises)
    if not all(v_col_source.get(oc) == v_lhs_alias for oc in outer_cols):
        return None

    # Resolve inner source (unwrapping inner SELECT DISTINCT if present!)
    inner_src = ctes[v_lhs_name].this if v_lhs_name in ctes else None
    if isinstance(inner_src, exp.Select) and inner_src.args.get("distinct") and not (inner_src.args.get("joins") or []) and not inner_src.args.get("group") and not inner_src.args.get("where"):
        # Verify inner_src passes through every outer_col unmodified under the same name
        inner_passthrough: set[str] = set()
        inner_has_star = any(isinstance(e, exp.Star) for e in inner_src.expressions)
        if not inner_has_star:
            for ie in inner_src.expressions:
                if isinstance(ie, exp.Column):
                    inner_passthrough.add(ie.name.lower())
                elif isinstance(ie, exp.Alias) and isinstance(ie.this, exp.Column) and ie.alias.lower() == ie.this.name.lower():
                    inner_passthrough.add(ie.alias.lower())
        if not inner_has_star and not outer_cols.issubset(inner_passthrough):
            return None
        inner_fc = inner_src.args.get("from_")
        if inner_fc is not None and isinstance(inner_fc.this, exp.Table) and inner_fc.this.name.lower() not in ctes:
            # Rewrite ast1 to select directly from inner_fc.this (stripping CTEs, preserving outer alias) and compare with ast2!
            cand = ast1.copy()
            cand.set("with_", None)
            repl_tbl = inner_fc.this.copy()
            if fc.this.args.get("alias"):
                repl_tbl.set("alias", fc.this.args["alias"].copy())
            else:
                repl_tbl.set("alias", None)
            cand.set("from_", exp.From(this=repl_tbl))
            if _norm_sql(cand) == _norm_sql(ast2):
                return VerificationResult(
                    status=ProofStatus.ALGEBRAICALLY_PROVEN,
                    rule_name="A4_view_dead_left_join_and_nested_distinct",
                    reason="Unbounded proof: view LEFT JOIN(s) have unique RHS and are unused; inner SELECT DISTINCT is absorbed by outer SELECT DISTINCT",
                )
    return None


def _is_bool_lit(node: exp.Expression, val: bool) -> bool:
    return isinstance(node, exp.Boolean) and bool(node.this) is val


def _is_non_null_literal(node: exp.Expression) -> bool:
    if isinstance(node, (exp.Literal, exp.Boolean)):
        return True
    if isinstance(node, exp.Neg) and isinstance(node.this, exp.Literal):
        return True
    return False


def _coalesce_conjunct_equiv(c1: exp.Expression, c2: exp.Expression, select: exp.Select, schema: Schema) -> str | None:
    """Check if WHERE conjunct c1 is algebraically equivalent to c2 under 3-valued NULL logic."""
    c1, c2 = _strip_parens(c1), _strip_parens(c2)

    # Pattern 1: COALESCE(col, FALSE)  <->  col = TRUE  (or COALESCE(col, FALSE) = TRUE <-> col = TRUE)
    co_expr = None
    if isinstance(c1, exp.Coalesce):
        co_expr = c1
    elif isinstance(c1, exp.EQ) and isinstance(c1.this, exp.Coalesce) and _is_bool_lit(c1.expression, True):
        co_expr = c1.this
    if co_expr is not None and len(co_expr.expressions) == 1:
        col, default = co_expr.this, co_expr.expressions[0]
        if isinstance(col, exp.Column) and _is_bool_lit(default, False):
            if _resolve_column_dtype(col, select, schema) == "BOOL":
                if (
                    isinstance(c2, exp.EQ)
                    and _norm_sql(c2.this) == _norm_sql(col)
                    and _is_bool_lit(c2.expression, True)
                ) or _norm_sql(c2) == _norm_sql(col):
                    return "COALESCE(bool_col, FALSE) <-> bool_col = TRUE (3-valued NULL exact)"

    # Pattern 2: COALESCE(col, lit) <> lit  <->  col <> lit
    if isinstance(c1, exp.NEQ) and isinstance(c1.this, exp.Coalesce) and len(c1.this.expressions) == 1:
        col, default = c1.this.this, c1.this.expressions[0]
        rhs = c1.expression
        if isinstance(col, exp.Column) and _is_non_null_literal(default) and _norm_sql(default) == _norm_sql(rhs):
            if (
                isinstance(c2, exp.NEQ)
                and _norm_sql(c2.this) == _norm_sql(col)
                and _norm_sql(c2.expression) == _norm_sql(rhs)
            ):
                return f"COALESCE({col.sql()}, {rhs.sql()}) <> {rhs.sql()} <-> {col.sql()} <> {rhs.sql()} (3-valued NULL exact)"

    # Pattern 3: NOT COALESCE(col, FALSE)  <->  (col = FALSE OR col IS NULL)  [or col = FALSE iff NOT NULL]
    if isinstance(c1, exp.Not) and isinstance(_strip_parens(c1.this), exp.Coalesce):
        co = _strip_parens(c1.this)
        if len(co.expressions) == 1 and isinstance(co.this, exp.Column) and _is_bool_lit(co.expressions[0], False):
            col = co.this
            if _resolve_column_dtype(col, select, schema) == "BOOL":
                col_s = _norm_sql(col)
                if isinstance(c2, exp.Or):
                    parts = {_norm_sql(_strip_parens(c2.this)), _norm_sql(_strip_parens(c2.expression))}
                    if parts == {f"{col_s} = false", f"{col_s} is null"}:
                        return f"NOT COALESCE({col.sql()}, FALSE) <-> ({col.sql()} = FALSE OR {col.sql()} IS NULL)"
                if isinstance(c2, exp.EQ) and _norm_sql(c2.this) == col_s and _is_bool_lit(c2.expression, False):
                    if _resolve_column_nullable(col, select, schema) is False:
                        return f"NOT COALESCE({col.sql()}, FALSE) <-> {col.sql()} = FALSE (verified NOT NULL in schema)"

    # Pattern 4: COALESCE(col, lit) = lit  <->  (col = lit OR col IS NULL) [or col = lit iff NOT NULL]
    if isinstance(c1, exp.EQ) and isinstance(c1.this, exp.Coalesce) and len(c1.this.expressions) == 1:
        col, default = c1.this.this, c1.this.expressions[0]
        rhs = c1.expression
        if isinstance(col, exp.Column) and _is_non_null_literal(default) and _norm_sql(default) == _norm_sql(rhs):
            col_s, lit_s = _norm_sql(col), _norm_sql(rhs)
            if isinstance(c2, exp.Or):
                parts = {_norm_sql(_strip_parens(c2.this)), _norm_sql(_strip_parens(c2.expression))}
                if parts == {f"{col_s} = {lit_s}", f"{col_s} is null"}:
                    return f"COALESCE({col.sql()}, {rhs.sql()}) = {rhs.sql()} <-> ({col.sql()} = {rhs.sql()} OR {col.sql()} IS NULL)"
            if isinstance(c2, exp.EQ) and _norm_sql(c2.this) == col_s and _norm_sql(c2.expression) == lit_s:
                if _resolve_column_nullable(col, select, schema) is False:
                    return f"COALESCE({col.sql()}, {rhs.sql()}) = {rhs.sql()} <-> {col.sql()} = {rhs.sql()} (verified NOT NULL in schema)"

    return None


def _rule_a5_coalesce_where_unwrap(ast1: exp.Expression, ast2: exp.Expression, schema: Schema) -> VerificationResult | None:
    """Rule A5: Unbounded 3-valued-NULL-safe COALESCE unwrapping in WHERE."""
    if not isinstance(ast1, exp.Select) or not isinstance(ast2, exp.Select):
        return None
    w1, w2 = ast1.args.get("where"), ast2.args.get("where")
    if w1 is None or w2 is None:
        return None
    # Verify everything outside WHERE is identical
    s1, s2 = ast1.copy(), ast2.copy()
    s1.set("where", None)
    s2.set("where", None)
    if _norm_sql(s1) != _norm_sql(s2):
        return None

    c1s = _split_conjuncts(w1.this)
    c2s = _split_conjuncts(w2.this)
    if len(c1s) != len(c2s):
        return None

    reasons: list[str] = []
    for a, b in zip(c1s, c2s):
        if _norm_sql(a) == _norm_sql(b):
            continue
        r = _coalesce_conjunct_equiv(a, b, ast1, schema) or _coalesce_conjunct_equiv(b, a, ast2, schema)
        if r is None:
            return None
        reasons.append(r)

    if reasons:
        return VerificationResult(
            status=ProofStatus.ALGEBRAICALLY_PROVEN,
            rule_name="A5_coalesce_where_unwrap",
            reason=f"Unbounded proof: {'; '.join(reasons)}",
        )
    return None


_NEG_CMP_MAP = {
    exp.GTE: exp.LT,
    exp.GT: exp.LTE,
    exp.LTE: exp.GT,
    exp.LT: exp.GTE,
    exp.EQ: exp.NEQ,
    exp.NEQ: exp.EQ,
}


def _negated_atomic_cmp(p: exp.Expression) -> tuple[exp.Column, exp.Expression] | None:
    p = _strip_parens(p)
    for cls, neg_cls in _NEG_CMP_MAP.items():
        if isinstance(p, cls) and isinstance(p.this, exp.Column):
            rhs = p.expression
            if _is_non_null_literal(rhs) or (isinstance(rhs, exp.Cast) and _is_non_null_literal(rhs.this)):
                return p.this, neg_cls(this=p.this.copy(), expression=rhs.copy())
    return None


def _rule_a6_or_to_disjoint_union_all(ast1: exp.Expression, ast2: exp.Expression, schema: Schema) -> VerificationResult | None:
    """Rule A6: SELECT ... FROM T WHERE P OR Q  <->  branch(P) UNION ALL branch(Q AND (neg(P) OR col IS NULL))."""
    if not isinstance(ast1, exp.Select) or not isinstance(ast2, exp.Union):
        return None
    if ast2.args.get("distinct", True):
        return None  # Must be UNION ALL
    if ast1.args.get("distinct") or ast1.args.get("group") or ast1.args.get("having") or ast1.args.get("qualify"):
        return None
    if any(isinstance(n, (exp.AggFunc, exp.Window)) for n in ast1.walk()):
        return None
    w1 = ast1.args.get("where")
    if w1 is None:
        return None
    w_expr = _strip_parens(w1.this)
    if not isinstance(w_expr, exp.Or):
        return None

    b1, b2 = ast2.this, ast2.expression
    if not isinstance(b1, exp.Select) or not isinstance(b2, exp.Select):
        return None
    # Base SELECT shape (everything except WHERE) must match identically across ast1, b1, b2
    base0, base1, base2 = ast1.copy(), b1.copy(), b2.copy()
    base0.set("where", None)
    base1.set("where", None)
    base2.set("where", None)
    if not (_norm_sql(base0) == _norm_sql(base1) == _norm_sql(base2)):
        return None
    if b1.args.get("where") is None or b2.args.get("where") is None:
        return None

    p_expr = _strip_parens(w_expr.this)
    q_expr = _strip_parens(w_expr.expression)
    # Branch 1 must be WHERE P
    if _norm_sql(_strip_parens(b1.args["where"].this)) != _norm_sql(p_expr):
        return None

    neg_info = _negated_atomic_cmp(p_expr)
    if neg_info is None:
        return None
    p_col, neg_p = neg_info

    # Branch 2 must be WHERE Q AND <guard>
    b2_conjs = _split_conjuncts(b2.args["where"].this)
    q_conjs = _split_conjuncts(q_expr)
    q_norm = [_norm_sql(c) for c in q_conjs]
    b2_norm = [_norm_sql(c) for c in b2_conjs]
    # Remove q_conjs from b2_conjs; remaining conjunct must be the exact disjointness guard!
    rem: list[exp.Expression] = []
    q_rem = list(q_norm)
    for c, cn in zip(b2_conjs, b2_norm):
        if cn in q_rem:
            q_rem.remove(cn)
        else:
            rem.append(_strip_parens(c))
    if q_rem or len(rem) != 1:
        return None

    guard = rem[0]
    neg_s = _norm_sql(neg_p)
    null_s = f"{_norm_sql(p_col)} is null"
    if isinstance(guard, exp.Or):
        g_parts = {_norm_sql(_strip_parens(guard.this)), _norm_sql(_strip_parens(guard.expression))}
        if g_parts == {neg_s, null_s}:
            return VerificationResult(
                status=ProofStatus.ALGEBRAICALLY_PROVEN,
                rule_name="A6_or_to_disjoint_union_all",
                reason=f"Unbounded proof: OR split into disjoint UNION ALL with exact 3-valued NULL guard ({neg_p.sql()} OR {p_col.sql()} IS NULL)",
            )
    if _norm_sql(guard) == neg_s:
        if _resolve_column_nullable(p_col, ast1, schema) is False:
            return VerificationResult(
                status=ProofStatus.ALGEBRAICALLY_PROVEN,
                rule_name="A6_or_to_disjoint_union_all_not_null",
                reason=f"Unbounded proof: OR split into disjoint UNION ALL with guard ({neg_p.sql()}) verified NOT NULL in schema",
            )
    return None


def _next_month_start(year: int, month: int) -> dt.datetime:
    if month == 12:
        return dt.datetime(year + 1, 1, 1, 0, 0, 0)
    return dt.datetime(year, month + 1, 1, 0, 0, 0)


def _extract_ts_literal(node: exp.Expression) -> dt.datetime | None:
    if isinstance(node, exp.Cast) and isinstance(node.this, exp.Literal) and node.this.is_string:
        raw = str(node.this.this).strip().replace("T", " ")
        if raw.endswith("Z"):
            raw = raw[:-1]
        elif raw.upper().endswith(" UTC"):
            raw = raw[:-4]
        try:
            if len(raw) == 10:
                return dt.datetime.fromisoformat(raw + " 00:00:00")
            parsed = dt.datetime.fromisoformat(raw)
            if parsed.microsecond == 0:
                return parsed
        except ValueError:
            return None
    return None


def _parse_date_extractor_window(conjs: list[exp.Expression]) -> tuple[str, dt.datetime | None, dt.datetime | None, str] | None:
    """Recognize EXTRACT(YEAR/MONTH[/DAY]), STRFTIME('%Y-%m'), or DATE_TRUNC('day', col) predicates
    and compute their exact mathematically equivalent half-open timestamp interval [lo, hi)."""
    # 1. STRFTIME(col, '%Y-%m') = 'YYYY-MM' or FORMAT_TIMESTAMP('%Y-%m', col) = 'YYYY-MM'
    if len(conjs) == 1 and isinstance(conjs[0], exp.EQ):
        eq = conjs[0]
        lhs, rhs = eq.this, eq.expression
        if isinstance(rhs, exp.Literal) and rhs.is_string:
            val = str(rhs.this).strip()
            m_ym = re.fullmatch(r"(\d{4})-(\d{2})", val)
            if m_ym and isinstance(lhs, (exp.TimeToStr, exp.Anonymous)):
                fmt_node = lhs.args.get("format") if isinstance(lhs, exp.TimeToStr) else None
                col_node = lhs.this if isinstance(lhs, exp.TimeToStr) else None
                fmt_str = str(fmt_node.this) if isinstance(fmt_node, exp.Literal) else ""
                if isinstance(lhs, exp.Anonymous) and lhs.name.upper() in ("STRFTIME", "FORMAT_TIMESTAMP", "FORMAT_DATE"):
                    args = list(lhs.expressions)
                    if len(args) == 2:
                        if isinstance(args[0], exp.Column) and isinstance(args[1], exp.Literal):
                            col_node, fmt_str = args[0], str(args[1].this)
                        elif isinstance(args[1], exp.Column) and isinstance(args[0], exp.Literal):
                            col_node, fmt_str = args[1], str(args[0].this)
                if isinstance(col_node, exp.Column) and fmt_str == "%Y-%m":
                    y, mo = int(m_ym.group(1)), int(m_ym.group(2))
                    if 1 <= mo <= 12:
                        return _norm_sql(col_node), dt.datetime(y, mo, 1, 0, 0, 0), _next_month_start(y, mo), f"STRFTIME({col_node.sql()}, '%Y-%m') = '{val}'"

    # 2. DATE_TRUNC('day', col) >= / <= / = TIMESTAMP 'YYYY-MM-DD 00:00:00'
    if len(conjs) == 1 and isinstance(conjs[0], (exp.GTE, exp.LTE, exp.EQ, exp.GT, exp.LT)):
        cmp = conjs[0]
        if isinstance(cmp.this, (exp.TimestampTrunc, exp.DateTrunc)) and isinstance(cmp.this.this, exp.Column):
            unit = (cmp.this.args.get("unit").name if cmp.this.args.get("unit") is not None else "").upper()
            ts = _extract_ts_literal(cmp.expression)
            if unit == "DAY" and ts is not None and ts.hour == 0 and ts.minute == 0 and ts.second == 0:
                col_s = _norm_sql(cmp.this.this)
                next_day = ts + dt.timedelta(days=1)
                if isinstance(cmp, exp.GTE):
                    return col_s, ts, None, f"DATE_TRUNC('day', {cmp.this.this.sql()}) >= {ts}"
                if isinstance(cmp, exp.LT):
                    return col_s, None, ts, f"DATE_TRUNC('day', {cmp.this.this.sql()}) < {ts}"
                if isinstance(cmp, exp.LTE):
                    return col_s, None, next_day, f"DATE_TRUNC('day', {cmp.this.this.sql()}) <= {ts}"
                if isinstance(cmp, exp.GT):
                    return col_s, next_day, None, f"DATE_TRUNC('day', {cmp.this.this.sql()}) > {ts}"
                if isinstance(cmp, exp.EQ):
                    return col_s, ts, next_day, f"DATE_TRUNC('day', {cmp.this.this.sql()}) = {ts}"

    # 3. EXTRACT(YEAR FROM col) = Y AND EXTRACT(MONTH FROM col) = M [AND EXTRACT(DAY FROM col) >= D]
    year_v: int | None = None
    month_v: int | None = None
    day_gte: int | None = None
    day_eq: int | None = None
    col_s: str | None = None
    for c in conjs:
        if not isinstance(c, (exp.EQ, exp.GTE)):
            return None
        if not isinstance(c.this, exp.Extract) or not isinstance(c.expression, exp.Literal) or not c.expression.is_int:
            return None
        part = c.this.this.name.upper() if c.this.this is not None else ""
        target_col = c.this.expression
        if not isinstance(target_col, exp.Column):
            return None
        cs = _norm_sql(target_col)
        if col_s is None:
            col_s = cs
        elif col_s != cs:
            return None
        iv = int(c.expression.this)
        if part == "YEAR" and isinstance(c, exp.EQ):
            year_v = iv
        elif part == "MONTH" and isinstance(c, exp.EQ):
            month_v = iv
        elif part == "DAY" and isinstance(c, exp.GTE):
            day_gte = iv
        elif part == "DAY" and isinstance(c, exp.EQ):
            day_eq = iv
        else:
            return None

    if col_s is not None and year_v is not None:
        try:
            if month_v is None and day_gte is None and day_eq is None:
                return col_s, dt.datetime(year_v, 1, 1, 0, 0, 0), dt.datetime(year_v + 1, 1, 1, 0, 0, 0), f"EXTRACT(YEAR) = {year_v}"
            if month_v is not None and 1 <= month_v <= 12:
                hi = _next_month_start(year_v, month_v)
                if day_eq is not None:
                    lo = dt.datetime(year_v, month_v, day_eq, 0, 0, 0)
                    return col_s, lo, lo + dt.timedelta(days=1), f"EXTRACT(Y/M/D) = {year_v}-{month_v:02d}-{day_eq:02d}"
                start_day = day_gte if day_gte is not None else 1
                lo = dt.datetime(year_v, month_v, start_day, 0, 0, 0)
                return col_s, lo, hi, f"EXTRACT(YEAR={year_v}, MONTH={month_v}, DAY>={start_day})"
        except ValueError:
            return None
    return None


def _parse_direct_range_window(conjs: list[exp.Expression]) -> tuple[str, dt.datetime | None, dt.datetime | None] | None:
    lo: dt.datetime | None = None
    hi: dt.datetime | None = None
    col_s: str | None = None
    for c in conjs:
        if not isinstance(c, (exp.GTE, exp.LT)) or not isinstance(c.this, exp.Column):
            return None
        ts = _extract_ts_literal(c.expression)
        if ts is None:
            return None
        cs = _norm_sql(c.this)
        if col_s is None:
            col_s = cs
        elif col_s != cs:
            return None
        if isinstance(c, exp.GTE) and lo is None:
            lo = ts
        elif isinstance(c, exp.LT) and hi is None:
            hi = ts
        else:
            return None
    if col_s is None or (lo is None and hi is None):
        return None
    return col_s, lo, hi


def _rule_a7_date_extractor_to_range(ast1: exp.Expression, ast2: exp.Expression, schema: Schema) -> VerificationResult | None:
    """Rule A7: Unbounded equivalence of calendar date/timestamp extractors <-> exact half-open [lo, hi) range."""
    if not isinstance(ast1, exp.Select) or not isinstance(ast2, exp.Select):
        return None
    w1, w2 = ast1.args.get("where"), ast2.args.get("where")
    if w1 is None or w2 is None:
        return None
    s1, s2 = ast1.copy(), ast2.copy()
    s1.set("where", None)
    s2.set("where", None)
    if _norm_sql(s1) != _norm_sql(s2):
        return None

    c1s = _split_conjuncts(w1.this)
    c2s = _split_conjuncts(w2.this)
    # Remove identical shared conjuncts so extra WHERE filters don't block the rule
    c2_norm = [_norm_sql(c) for c in c2s]
    rem1: list[exp.Expression] = []
    rem2_idx = list(range(len(c2s)))
    for c in c1s:
        cn = _norm_sql(c)
        match_i = next((i for i in rem2_idx if c2_norm[i] == cn), None)
        if match_i is not None:
            rem2_idx.remove(match_i)
        else:
            rem1.append(c)
    rem2 = [c2s[i] for i in rem2_idx]
    if not rem1 or not rem2:
        return None

    ext = _parse_date_extractor_window(rem1)
    rng = _parse_direct_range_window(rem2)
    if ext is not None and rng is not None:
        ec, elo, ehi, desc = ext
        rc, rlo, rhi = rng
        if ec == rc and elo == rlo and ehi == rhi:
            # Verify column is DATE/TIMESTAMP in schema
            col_node = next((c for c in rem2[0].find_all(exp.Column) if _norm_sql(c) == rc), None)
            if col_node is not None and _resolve_column_dtype(col_node, ast1, schema) in ("TIMESTAMP", "DATE"):
                return VerificationResult(
                    status=ProofStatus.ALGEBRAICALLY_PROVEN,
                    rule_name="A7_date_extractor_to_range",
                    reason=f"Unbounded proof: {desc} <-> exact half-open interval [{rlo}, {rhi})",
                )
    return None


def _rule_a8_repeated_source_union_all_cross_join(
    ast1: exp.Expression, ast2: exp.Expression, schema: Schema
) -> VerificationResult | None:
    """Rule A8: Unbounded bag equivalence of 2x UNION ALL over identical source R <-> single scan R CROSS JOIN VALUES(0),(1)."""
    if not isinstance(ast1, exp.Union) or not isinstance(ast2, exp.Select):
        return None
    if ast1.args.get("distinct", True):
        return None
    b1, b2 = ast1.this, ast1.expression
    if not isinstance(b1, exp.Select) or not isinstance(b2, exp.Select):
        return None
    # Both branches must be plain projections from the exact same table/CTE with no joins/where/group/distinct/agg/window
    for br in (b1, b2):
        if br.args.get("joins") or br.args.get("where") or br.args.get("group") or br.args.get("having") or br.args.get("distinct") or br.args.get("qualify"):
            return None
        if any(isinstance(n, (exp.AggFunc, exp.Window)) for n in br.walk()):
            return None
    f1, f2 = b1.args.get("from_"), b2.args.get("from_")
    if not (f1 and f2 and isinstance(f1.this, exp.Table) and isinstance(f2.this, exp.Table)):
        return None
    if f1.this.name.lower() != f2.this.name.lower():
        return None
    if len(b1.expressions) != len(b2.expressions) or not b1.expressions:
        return None

    # Check ast2 has identical WITH clause (if any), same FROM table, and exactly 1 CROSS JOIN VALUES with 2 distinct rows
    w1, w2 = ast1.args.get("with_"), ast2.args.get("with_")
    if (w1 is None) != (w2 is None):
        return None
    if w1 is not None and w2 is not None and _norm_sql(w1) != _norm_sql(w2):
        return None
    f_out = ast2.args.get("from_")
    if not (f_out and isinstance(f_out.this, exp.Table) and f_out.this.name.lower() == f1.this.name.lower()):
        return None
    if ast2.args.get("where") or ast2.args.get("group") or ast2.args.get("having") or ast2.args.get("distinct") or ast2.args.get("qualify"):
        return None
    j_out = list(ast2.args.get("joins") or [])
    if len(j_out) != 1 or (j_out[0].kind or "").upper() != "CROSS" or (j_out[0].side or "") != "":
        return None
    val_node = j_out[0].this
    v0: exp.Expression | None = None
    v1: exp.Expression | None = None
    val_tbl = ""
    val_col = ""
    if isinstance(val_node, exp.Subquery) and isinstance(val_node.this, exp.Values):
        val_alias_node = val_node.args.get("alias")
        val_node = val_node.this
    elif isinstance(val_node, exp.Subquery) and isinstance(val_node.this, exp.Select):
        # Snowflake idiomatic form: (SELECT column1 AS _branch FROM VALUES (0), (1)) AS _s
        sub_sel = val_node.this
        sub_from = sub_sel.args.get("from_")
        sub_val = sub_from.this if sub_from is not None else None
        if isinstance(sub_val, exp.Subquery):
            sub_val = sub_val.this
        if (
            isinstance(sub_val, exp.Values)
            and len(sub_val.expressions) == 2
            and len(sub_sel.expressions) == 1
            and not (sub_sel.args.get("joins") or [])
            and sub_sel.args.get("where") is None
            and sub_sel.args.get("group") is None
            and sub_sel.args.get("distinct") is None
        ):
            t0, t1 = sub_val.expressions[0], sub_val.expressions[1]
            v0 = t0.expressions[0] if isinstance(t0, exp.Tuple) and len(t0.expressions) == 1 else None
            v1 = t1.expressions[0] if isinstance(t1, exp.Tuple) and len(t1.expressions) == 1 else None
            proj0 = sub_sel.expressions[0]
            if isinstance(proj0, exp.Alias) and proj0.alias:
                val_col = proj0.alias.lower()
            elif isinstance(proj0, exp.Column) and proj0.name:
                val_col = proj0.name.lower()
            sub_alias = val_node.args.get("alias")
            if isinstance(sub_alias, exp.TableAlias) and sub_alias.name:
                val_tbl = sub_alias.name.lower()
        val_alias_node = None
    elif isinstance(val_node, exp.Values):
        val_alias_node = val_node.args.get("alias")
    elif isinstance(val_node, exp.Unnest) and len(val_node.expressions) == 1 and isinstance(val_node.expressions[0], exp.Array):
        arr = val_node.expressions[0]
        if len(arr.expressions) == 2 and all(isinstance(s, exp.Struct) and len(s.expressions) == 1 and isinstance(s.expressions[0], exp.PropertyEQ) for s in arr.expressions):
            p0, p1 = arr.expressions[0].expressions[0], arr.expressions[1].expressions[0]
            if p0.this.name.lower() == p1.this.name.lower():
                v0, v1 = p0.expression, p1.expression
                val_col = p0.this.name.lower()
                ua = val_node.args.get("alias")
                if isinstance(ua, exp.TableAlias):
                    val_tbl = (ua.name or (ua.columns[0].name if ua.columns else "")).lower()
        elif len(arr.expressions) == 2 and all(_is_non_null_literal(x) for x in arr.expressions):
            # BigQuery idiomatic form: CROSS JOIN UNNEST([0, 1]) AS _branch
            v0, v1 = arr.expressions[0], arr.expressions[1]
            ua = val_node.args.get("alias")
            if isinstance(ua, exp.TableAlias):
                col_ident = (ua.columns[0].name if ua.columns else ua.name) or ""
                val_col = col_ident.lower()
                val_tbl = (ua.name or "").lower()
        val_alias_node = None
    else:
        return None

    if isinstance(val_node, exp.Values):
        if len(val_node.expressions) != 2:
            return None
        t0, t1 = val_node.expressions[0], val_node.expressions[1]
        v0 = t0.expressions[0] if isinstance(t0, exp.Tuple) and len(t0.expressions) == 1 else None
        v1 = t1.expressions[0] if isinstance(t1, exp.Tuple) and len(t1.expressions) == 1 else None
        if not (isinstance(val_alias_node, exp.TableAlias) and val_alias_node.name and len(val_alias_node.columns) == 1):
            return None
        val_tbl = val_alias_node.name.lower()
        val_col = val_alias_node.columns[0].name.lower()

    if v0 is None or v1 is None or not val_col or not (_is_non_null_literal(v0) and _is_non_null_literal(v1)) or _norm_sql(v0) == _norm_sql(v1):
        return None

    if len(ast2.expressions) != len(b1.expressions):
        return None

    # Verify each output column i in ast2 evaluates to e1_i when tag == v0 and e2_i when tag == v1
    def _strip_alias_prefix(expr: exp.Expression, tbl_aliases: set[str]) -> str:
        c = expr.copy()
        for col in c.find_all(exp.Column):
            if col.table and col.table.lower() in tbl_aliases:
                col.set("table", None)
        return _norm_sql(c)

    src_aliases = {
        f1.this.name.lower(),
        (f1.this.alias or f1.this.name).lower(),
        (f2.this.alias or f2.this.name).lower(),
        (f_out.this.alias or f_out.this.name).lower(),
    }

    for e1, e2, eo in zip(b1.expressions, b2.expressions, ast2.expressions):
        t1_e = e1.this if isinstance(e1, exp.Alias) else e1
        t2_e = e2.this if isinstance(e2, exp.Alias) else e2
        to_e = eo.this if isinstance(eo, exp.Alias) else eo
        s1 = _strip_alias_prefix(t1_e, src_aliases)
        s2 = _strip_alias_prefix(t2_e, src_aliases)
        so = _strip_alias_prefix(to_e, src_aliases)
        if s1 == s2 == so:
            continue
        # Check direct tag column reference (e.g. `s.tx_type` when e1 = 'debit' and e2 = 'credit')
        if isinstance(to_e, exp.Column) and (to_e.table or "").lower() in ("", val_tbl) and to_e.name.lower() == val_col:
            if _norm_sql(t1_e) == _norm_sql(v0) and _norm_sql(t2_e) == _norm_sql(v1):
                continue
            return None
        # Check CASE WHEN tag = v0 THEN e1 ELSE e2 END
        if isinstance(to_e, exp.Case) and to_e.this is None and len(to_e.args.get("ifs") or []) == 1 and to_e.args.get("default") is not None:
            if_n = to_e.args["ifs"][0]
            cond = _strip_parens(if_n.this)
            if isinstance(cond, exp.EQ) and isinstance(cond.this, exp.Column) and (cond.this.table or "").lower() in ("", val_tbl) and cond.this.name.lower() == val_col:
                then_s = _strip_alias_prefix(if_n.args["true"], src_aliases)
                else_s = _strip_alias_prefix(to_e.args["default"], src_aliases)
                if _norm_sql(cond.expression) == _norm_sql(v0) and then_s == s1 and else_s == s2:
                    continue
                if _norm_sql(cond.expression) == _norm_sql(v1) and then_s == s2 and else_s == s1:
                    continue
        return None

    return VerificationResult(
        status=ProofStatus.ALGEBRAICALLY_PROVEN,
        rule_name="A8_repeated_source_union_all_cross_join",
        reason=f"Unbounded proof: 2x UNION ALL over '{f1.this.name}' is bag-equivalent to single scan CROSS JOIN 2-row VALUES",
    )


def _flatten_union_all(node: exp.Expression) -> list[exp.Select] | None:
    if isinstance(node, exp.Select):
        return [node]
    if isinstance(node, exp.Union) and not node.args.get("distinct", True):
        l = _flatten_union_all(node.this)
        r = _flatten_union_all(node.expression)
        if l is not None and r is not None:
            return l + r
    return None


def _rule_a9_disjoint_union_all_group_by_collapse(
    ast1: exp.Expression, ast2: exp.Expression, schema: Schema
) -> VerificationResult | None:
    """Rule A9: M-branch UNION ALL over same table with disjoint `col = lit_i` filters + GROUP BY -> single pass."""
    branches = _flatten_union_all(ast1)
    if branches is None or len(branches) < 2 or not isinstance(ast2, exp.Select):
        return None
    if ast1.args.get("with_") or ast2.args.get("with_"):
        return None
    if ast2.args.get("joins") or ast2.args.get("having") or ast2.args.get("distinct") or ast2.args.get("qualify"):
        return None
    if ast2.args.get("group") is None or ast2.args.get("where") is None:
        return None

    # Every branch must scan the exact same base table with no joins/having/distinct/qualify and identical GROUP BY keys
    f_out = ast2.args.get("from_")
    if not (f_out and isinstance(f_out.this, exp.Table)):
        return None
    base_tbl = f_out.this.name.lower()
    if not schema.has_table(base_tbl):
        return None

    base_gb: list[str] | None = None
    branch_tags: list[tuple[str, str, list[exp.Expression]]] = []  # (disc_col, disc_lit_sql, extra_conjs)
    disc_col_name: str | None = None
    branch_outputs: list[tuple[exp.Expression, list[exp.Expression]]] = []  # (tag_lit, other_exprs)

    for br in branches:
        if br.args.get("joins") or br.args.get("having") or br.args.get("distinct") or br.args.get("qualify"):
            return None
        bf = br.args.get("from_")
        if not (bf and isinstance(bf.this, exp.Table) and bf.this.name.lower() == base_tbl):
            return None
        if br.args.get("group") is None or br.args.get("where") is None:
            return None
        gb_s = [_norm_sql(g) for g in br.args["group"].expressions]
        if base_gb is None:
            base_gb = gb_s
        elif gb_s != base_gb:
            return None
        if len(br.expressions) != len(ast2.expressions):
            return None

    # Find which single column is compared with `col = distinct_lit_i` across every branch!
    all_conjs = [_split_conjuncts(br.args["where"].this) for br in branches]
    cand_cols = {
        _norm_sql(c.this)
        for c in all_conjs[0]
        if isinstance(c, exp.EQ) and isinstance(c.this, exp.Column) and _is_non_null_literal(c.expression)
    }
    chosen_col: str | None = None
    chosen_lits: list[str] = []
    shared_extra: list[str] | None = None

    for cc in sorted(cand_cols):
        lits: list[str] = []
        extras_list: list[list[str]] = []
        ok = True
        for conjs in all_conjs:
            matched_lit = None
            ext: list[str] = []
            for c in conjs:
                if isinstance(c, exp.EQ) and isinstance(c.this, exp.Column) and _norm_sql(c.this) == cc and _is_non_null_literal(c.expression) and matched_lit is None:
                    matched_lit = _norm_sql(c.expression)
                else:
                    ext.append(_norm_sql(c))
            if matched_lit is None:
                ok = False
                break
            lits.append(matched_lit)
            extras_list.append(sorted(ext))
        if ok and len(set(lits)) == len(lits) and all(e == extras_list[0] for e in extras_list):
            chosen_col = cc
            chosen_lits = lits
            shared_extra = extras_list[0]
            break

    if chosen_col is None or shared_extra is None or base_gb is None:
        return None

    # Verify ast2 GROUP BY is base_gb + [chosen_col] (order-insensitive)
    gb2 = [_norm_sql(g) for g in ast2.args["group"].expressions]
    if sorted(gb2) != sorted([*base_gb, chosen_col]):
        return None

    # Verify ast2 WHERE is `chosen_col IN (chosen_lits)` + shared_extra
    w2_conjs = _split_conjuncts(ast2.args["where"].this)
    in_matched = False
    w2_extras: list[str] = []
    for c in w2_conjs:
        if isinstance(c, exp.In) and isinstance(c.this, exp.Column) and _norm_sql(c.this) == chosen_col and not c.args.get("query"):
            in_lits = {_norm_sql(x) for x in c.expressions}
            if in_lits == set(chosen_lits):
                in_matched = True
                continue
        w2_extras.append(_norm_sql(c))
    if not in_matched or sorted(w2_extras) != shared_extra:
        return None

    # Verify every projected column i matches across branches:
    # Either identical expression across all branches & ast2, OR constant literal per branch matching CASE chosen_col WHEN lit_j THEN tag_j END!
    for col_i in range(len(ast2.expressions)):
        eo = ast2.expressions[col_i]
        to = eo.this if isinstance(eo, exp.Alias) else eo
        br_exprs = [(br.expressions[col_i].this if isinstance(br.expressions[col_i], exp.Alias) else br.expressions[col_i]) for br in branches]
        br_norms = [_norm_sql(e) for e in br_exprs]
        if all(n == _norm_sql(to) for n in br_norms):
            continue
        # Check CASE chosen_col WHEN lit_j THEN br_expr_j END (simple or searched CASE)
        if isinstance(to, exp.Case) and to.args.get("default") is None:
            mapping: dict[str, str] = {}
            if to.this is not None and _norm_sql(to.this) == chosen_col:
                for if_n in to.args.get("ifs") or []:
                    mapping[_norm_sql(if_n.this)] = _norm_sql(if_n.args["true"])
            elif to.this is None:
                for if_n in to.args.get("ifs") or []:
                    cond = _strip_parens(if_n.this)
                    if isinstance(cond, exp.EQ) and isinstance(cond.this, exp.Column) and _norm_sql(cond.this) == chosen_col:
                        mapping[_norm_sql(cond.expression)] = _norm_sql(if_n.args["true"])
            if len(mapping) == len(chosen_lits) and all(mapping.get(lit) == bn for lit, bn in zip(chosen_lits, br_norms)):
                continue
        return None

    return VerificationResult(
        status=ProofStatus.ALGEBRAICALLY_PROVEN,
        rule_name="A9_disjoint_union_all_group_by_collapse",
        reason=f"Unbounded proof: {len(branches)}-branch UNION ALL over disjoint {chosen_col} values collapses to single-pass GROUP BY",
    )


def try_algebraic_proof(ast1: exp.Expression, ast2: exp.Expression, schema: Schema) -> VerificationResult | None:
    """Attempt an unbounded sound algebraic equivalence proof. Returns None if no rule applies."""
    if _has_disallowed_or_volatile(ast1) or _has_disallowed_or_volatile(ast2):
        return None

    if _norm_sql(ast1) == _norm_sql(ast2):
        # Ensure all referenced tables actually exist in schema (fail closed on unknown tables!)
        ctes = {c.alias.lower() for c in ast1.find_all(exp.CTE) if c.alias}
        if all(
            (t.name.lower() in ctes or schema.has_table(t.name))
            for t in ast1.find_all(exp.Table)
            if t.name
        ):
            return VerificationResult(
                status=ProofStatus.ALGEBRAICALLY_PROVEN,
                rule_name="A0_syntactic_identity",
                reason="Queries are syntactically identical after normalization",
            )

    rules = (
        _rule_a1_a2_dead_join,
        _rule_a3_redundant_distinct,
        _rule_a4_tides_view_distinct_and_dead_join,
        _rule_a5_coalesce_where_unwrap,
        _rule_a6_or_to_disjoint_union_all,
        _rule_a7_date_extractor_to_range,
        _rule_a8_repeated_source_union_all_cross_join,
        _rule_a9_disjoint_union_all_group_by_collapse,
    )
    for rule in rules:
        res = rule(ast1, ast2, schema)
        if res is not None:
            return res
        # Equivalence is symmetric: also check (ast2, ast1)
        res_rev = rule(ast2, ast1, schema)
        if res_rev is not None:
            return res_rev
    return None
