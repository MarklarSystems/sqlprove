"""Verified SQL rewrite candidates. Every rewrite fails closed through Algebra + Z3 + DuckDB."""

from __future__ import annotations

from dataclasses import dataclass
import datetime as dt

import duckdb
import sqlglot
from sqlglot import exp

from sqlprove.algebra import (
    _is_bool_lit,
    _is_non_null_literal,
    _negated_atomic_cmp,
    _norm_sql,
    _parse_date_extractor_window,
    _split_conjuncts,
    _strip_parens,
)
from sqlprove.cost import CostMeasurement, measure_duckdb_query
from sqlprove.prover import ProofStatus, VerificationResult, prove_equivalence
from sqlprove.schema import Schema
from sqlprove.targets import TargetDecision, TargetRuleAdvice, WarehouseTarget, evaluate_rule_for_target


@dataclass(frozen=True)
class RewriteCandidate:
    rule: str
    rewritten_sql: str
    verification: VerificationResult
    orig_cost: CostMeasurement | None = None
    rew_cost: CostMeasurement | None = None
    target_advice: TargetRuleAdvice | None = None


def _join_conjuncts(conjs: list[exp.Expression]) -> exp.Expression:
    acc = conjs[0].copy()
    for c in conjs[1:]:
        acc = exp.And(this=acc, expression=c.copy())
    return acc


def _cleanup_unused_ctes(sel: exp.Select) -> None:
    if not sel.args.get("with_"):
        return
    # Iteratively prune CTEs not referenced by outer query or kept CTEs
    ctes = list(sel.args["with_"].expressions)
    body = sel.copy()
    body.set("with_", None)
    needed = {t.name.lower() for t in body.find_all(exp.Table) if t.name}
    changed = True
    while changed:
        changed = False
        for c in ctes:
            if c.alias.lower() in needed:
                for t in c.this.find_all(exp.Table):
                    if t.name and t.name.lower() not in needed:
                        needed.add(t.name.lower())
                        changed = True
    kept = [c for c in ctes if c.alias.lower() in needed]
    if kept:
        sel.args["with_"].set("expressions", kept)
    else:
        sel.set("with_", None)


def _propose_dead_joins(ast: exp.Select, dialect: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    joins = list(ast.args.get("joins") or [])
    if not joins:
        return out
    has_star = any(
        isinstance(e, exp.Star) or (isinstance(e, exp.Column) and isinstance(e.this, exp.Star))
        for e in ast.expressions
    )
    if has_star:
        return out

    non_join_parts = [
        *ast.expressions,
        ast.args.get("where"),
        ast.args.get("group"),
        ast.args.get("having"),
        ast.args.get("qualify"),
    ]
    referenced = {
        c.table.lower()
        for part in non_join_parts
        if part is not None
        for c in part.find_all(exp.Column)
        if c.table
    }

    for idx, join in enumerate(joins):
        side = (join.side or "").upper()
        kind = (join.kind or "").upper()
        if side not in ("", "LEFT") or kind not in ("", "INNER", "OUTER"):
            continue
        rhs = join.this
        rhs_alias = (rhs.alias or rhs.name).lower() if isinstance(rhs, exp.Table) else (rhs.alias.lower() if hasattr(rhs, "alias") and rhs.alias else "")
        if not rhs_alias:
            continue
        other_join_refs = {
            c.table.lower()
            for j_i, oj in enumerate(joins)
            if j_i != idx and oj.args.get("on") is not None
            for c in oj.args["on"].find_all(exp.Column)
            if c.table
        }
        if rhs_alias not in (referenced | other_join_refs):
            cloned = ast.copy()
            new_joins = [j for j_idx, j in enumerate(cloned.args["joins"]) if j_idx != idx]
            cloned.set("joins", new_joins or None)
            _cleanup_unused_ctes(cloned)
            rule = f"eliminate_unused_left_join:{rhs_alias}" if side == "LEFT" else f"eliminate_unused_inner_join_fk:{rhs_alias}"
            out.append((rule, cloned.sql(dialect=dialect)))
    return out


def _propose_tides_view_distinct_collapse(ast: exp.Select, dialect: str) -> list[tuple[str, str]]:
    """Collapse `WITH feed_days AS (SELECT DISTINCT ... FROM base), ..., v AS (... LEFT JOIN ...) SELECT DISTINCT ... FROM v`."""
    if not ast.args.get("distinct") or not ast.args.get("with_") or (ast.args.get("joins") or []):
        return []
    fc = ast.args.get("from_")
    if fc is None or not isinstance(fc.this, exp.Table):
        return []
    ctes = {c.alias.lower(): c for c in ast.args["with_"].expressions if c.alias}
    vname = fc.this.name.lower()
    if vname not in ctes:
        return []
    vsel = ctes[vname].this
    if not isinstance(vsel, exp.Select) or not vsel.args.get("from_"):
        return []
    v_lhs = vsel.args["from_"].this
    if not isinstance(v_lhs, exp.Table):
        return []
    inner_name = v_lhs.name.lower()
    if inner_name not in ctes:
        return []
    inner_sel = ctes[inner_name].this
    if isinstance(inner_sel, exp.Select) and inner_sel.args.get("distinct") and inner_sel.args.get("from_"):
        base_tbl = inner_sel.args["from_"].this
        if isinstance(base_tbl, exp.Table) and base_tbl.name.lower() not in ctes:
            cloned = ast.copy()
            cloned.set("with_", None)
            repl_tbl = base_tbl.copy()
            if fc.this.args.get("alias"):
                repl_tbl.set("alias", fc.this.args["alias"].copy())
            else:
                repl_tbl.set("alias", None)
            cloned.set("from_", exp.From(this=repl_tbl))
            return [("collapse_view_dead_left_join_and_nested_distinct", cloned.sql(dialect=dialect))]
    return []


def _propose_coalesce_unwraps(ast: exp.Select, dialect: str) -> list[tuple[str, str]]:
    where = ast.args.get("where")
    if where is None:
        return []
    conjs = _split_conjuncts(where.this)
    out: list[tuple[str, str]] = []
    for idx, raw_c in enumerate(conjs):
        c = _strip_parens(raw_c)
        replacements: list[tuple[str, exp.Expression]] = []

        # COALESCE(col, FALSE)  /  COALESCE(col, FALSE) = TRUE -> col = TRUE
        co = c if isinstance(c, exp.Coalesce) else (c.this if isinstance(c, exp.EQ) and isinstance(c.this, exp.Coalesce) and _is_bool_lit(c.expression, True) else None)
        if co is not None and len(co.expressions) == 1 and isinstance(co.this, exp.Column) and _is_bool_lit(co.expressions[0], False):
            replacements.append(("unwrap_coalesce_bool_true", exp.EQ(this=co.this.copy(), expression=exp.Boolean(this=True))))

        # COALESCE(col, lit) <> lit -> col <> lit
        if isinstance(c, exp.NEQ) and isinstance(c.this, exp.Coalesce) and len(c.this.expressions) == 1:
            col, default = c.this.this, c.this.expressions[0]
            if isinstance(col, exp.Column) and _is_non_null_literal(default) and _norm_sql(default) == _norm_sql(c.expression):
                replacements.append(("unwrap_coalesce_neq_sentinel", exp.NEQ(this=col.copy(), expression=c.expression.copy())))

        # NOT COALESCE(col, FALSE) -> col = FALSE (iff NOT NULL) or (col = FALSE OR col IS NULL)
        if isinstance(c, exp.Not) and isinstance(_strip_parens(c.this), exp.Coalesce):
            nco = _strip_parens(c.this)
            if len(nco.expressions) == 1 and isinstance(nco.this, exp.Column) and _is_bool_lit(nco.expressions[0], False):
                col = nco.this
                replacements.append(("unwrap_not_coalesce_not_null", exp.EQ(this=col.copy(), expression=exp.Boolean(this=False))))
                replacements.append(
                    (
                        "unwrap_not_coalesce_null_safe",
                        exp.Paren(
                            this=exp.Or(
                                this=exp.EQ(this=col.copy(), expression=exp.Boolean(this=False)),
                                expression=exp.Is(this=col.copy(), expression=exp.Null()),
                            )
                        ),
                    )
                )

        # COALESCE(col, lit) = lit -> col = lit (iff NOT NULL) or (col = lit OR col IS NULL)
        if isinstance(c, exp.EQ) and isinstance(c.this, exp.Coalesce) and len(c.this.expressions) == 1:
            col, default = c.this.this, c.this.expressions[0]
            if isinstance(col, exp.Column) and _is_non_null_literal(default) and _norm_sql(default) == _norm_sql(c.expression):
                replacements.append(("unwrap_coalesce_eq_not_null", exp.EQ(this=col.copy(), expression=c.expression.copy())))
                replacements.append(
                    (
                        "unwrap_coalesce_eq_null_safe",
                        exp.Paren(
                            this=exp.Or(
                                this=exp.EQ(this=col.copy(), expression=c.expression.copy()),
                                expression=exp.Is(this=col.copy(), expression=exp.Null()),
                            )
                        ),
                    )
                )

        for rule_name, repl in replacements:
            new_conjs = [repl if i == idx else old.copy() for i, old in enumerate(conjs)]
            cloned = ast.copy()
            cloned.set("where", exp.Where(this=_join_conjuncts(new_conjs)))
            out.append((rule_name, cloned.sql(dialect=dialect)))
    return out


def _propose_or_to_union_all(ast: exp.Select, dialect: str) -> list[tuple[str, str]]:
    if ast.args.get("distinct") or ast.args.get("group") or ast.args.get("having") or ast.args.get("qualify"):
        return []
    if any(isinstance(n, (exp.AggFunc, exp.Window)) for n in ast.walk()):
        return []
    where = ast.args.get("where")
    if where is None:
        return []
    w = _strip_parens(where.this)
    if not isinstance(w, exp.Or):
        return []
    p_expr, q_expr = _strip_parens(w.this), _strip_parens(w.expression)
    neg_info = _negated_atomic_cmp(p_expr)
    if neg_info is None:
        return []
    p_col, neg_p = neg_info
    # Only split OR when Q references a different column than P (splitting same-column `x <> 'a' OR x IS NULL` hurts scan cost!)
    q_cols = {c.name.lower() for c in q_expr.find_all(exp.Column) if c.name}
    if not q_cols or q_cols == {p_col.name.lower()}:
        return []

    out: list[tuple[str, str]] = []
    # Candidate 1: null-safe guard (neg_p OR p_col IS NULL)
    b1 = ast.copy()
    b1.set("where", exp.Where(this=p_expr.copy()))
    b2_safe = ast.copy()
    guard_safe = exp.Paren(this=exp.Or(this=neg_p.copy(), expression=exp.Is(this=p_col.copy(), expression=exp.Null())))
    b2_safe.set("where", exp.Where(this=exp.And(this=q_expr.copy(), expression=guard_safe)))
    out.append(
        ("split_or_to_disjoint_union_all_null_safe", exp.Union(this=b1, expression=b2_safe, distinct=False).sql(dialect=dialect))
    )

    # Candidate 2: tighter guard (neg_p) — only passes prover if p_col is NOT NULL!
    b2_nn = ast.copy()
    b2_nn.set("where", exp.Where(this=exp.And(this=q_expr.copy(), expression=neg_p.copy())))
    out.append(
        ("split_or_to_disjoint_union_all_not_null", exp.Union(this=b1.copy(), expression=b2_nn, distinct=False).sql(dialect=dialect))
    )
    return out


def _ts_cast_node(ts: dt.datetime, dialect: str = "duckdb") -> exp.Cast:
    return exp.Cast(
        this=exp.Literal.string(ts.isoformat(sep=" ")),
        to=exp.DataType.build("TIMESTAMP", dialect=dialect),
    )


def _propose_date_extractor_to_range(ast: exp.Select, dialect: str) -> list[tuple[str, str]]:
    where = ast.args.get("where")
    if where is None:
        return []
    conjs = _split_conjuncts(where.this)
    # Partition conjuncts into date-extractor conjuncts vs remaining conjuncts
    date_conjs: list[exp.Expression] = []
    other_conjs: list[exp.Expression] = []
    for c in conjs:
        if any(isinstance(n, (exp.Extract, exp.TimeToStr, exp.TimestampTrunc, exp.DateTrunc)) for n in c.walk()) or (
            isinstance(c, exp.EQ) and isinstance(c.this, exp.Anonymous) and c.this.name.upper() in ("STRFTIME", "FORMAT_TIMESTAMP", "FORMAT_DATE")
        ):
            date_conjs.append(c)
        else:
            other_conjs.append(c)
    if not date_conjs:
        return []
    parsed = _parse_date_extractor_window(date_conjs)
    if parsed is None:
        return []
    col_s, lo, hi, _ = parsed
    # Recover original column node
    col_node = next((c.copy() for dc in date_conjs for c in dc.find_all(exp.Column) if _norm_sql(c) == col_s), None)
    if col_node is None:
        return []
    range_conjs: list[exp.Expression] = []
    if lo is not None:
        range_conjs.append(exp.GTE(this=col_node.copy(), expression=_ts_cast_node(lo, dialect)))
    if hi is not None:
        range_conjs.append(exp.LT(this=col_node.copy(), expression=_ts_cast_node(hi, dialect)))
    if not range_conjs:
        return []
    cloned = ast.copy()
    cloned.set("where", exp.Where(this=_join_conjuncts([*other_conjs, *range_conjs])))
    return [("rewrite_date_extractor_to_range", cloned.sql(dialect=dialect))]


def _propose_repeated_cte_union_all_collapse(ast: exp.Union, dialect: str) -> list[tuple[str, str]]:
    """Collapse `SELECT e1 FROM src UNION ALL SELECT e2 FROM src` (top-level or inside CTE) into single scan + CROSS JOIN VALUES."""
    if ast.args.get("distinct", True):
        return []
    b1, b2 = ast.this, ast.expression
    if not isinstance(b1, exp.Select) or not isinstance(b2, exp.Select):
        return []
    if b1.args.get("joins") or b2.args.get("joins") or b1.args.get("where") or b2.args.get("where") or b1.args.get("group") or b2.args.get("group") or b1.args.get("distinct") or b2.args.get("distinct"):
        return []
    f1, f2 = b1.args.get("from_"), b2.args.get("from_")
    if not (f1 and f2 and isinstance(f1.this, exp.Table) and isinstance(f2.this, exp.Table)):
        return []
    if f1.this.name.lower() != f2.this.name.lower():
        return []
    if len(b1.expressions) != len(b2.expressions) or not b1.expressions:
        return []
    # Skip trivial SELECT *
    if any(isinstance(e, exp.Star) for e in [*b1.expressions, *b2.expressions]):
        return []

    # Build combined projections: identical expressions stay as-is, differing ones become CASE WHEN _branch = 0 THEN e1 ELSE e2 END
    dl = dialect.lower()
    branch_col = (
        exp.Column(this=exp.to_identifier("_branch"))
        if dl == "bigquery"
        else exp.Column(this=exp.to_identifier("_branch"), table=exp.to_identifier("_s"))
    )
    proj_exprs: list[exp.Expression] = []
    for e1, e2 in zip(b1.expressions, b2.expressions):
        t1 = e1.this if isinstance(e1, exp.Alias) else e1
        t2 = e2.this if isinstance(e2, exp.Alias) else e2
        alias = e1.alias if isinstance(e1, exp.Alias) else (t1.name if isinstance(t1, exp.Column) else None)
        if _norm_sql(t1) == _norm_sql(t2):
            expr = t1.copy()
        else:
            expr = exp.Case(
                ifs=[
                    exp.If(
                        this=exp.EQ(
                            this=branch_col.copy(),
                            expression=exp.Literal.number(0),
                        ),
                        true=t1.copy(),
                    )
                ],
                default=t2.copy(),
            )
        proj_exprs.append(exp.Alias(this=expr, alias=exp.to_identifier(alias)) if alias else expr)

    if dl == "bigquery":
        join_rhs: exp.Expression = exp.Unnest(
            expressions=[exp.Array(expressions=[exp.Literal.number(0), exp.Literal.number(1)])],
            alias=exp.TableAlias(columns=[exp.to_identifier("_branch")]),
        )
    elif dl == "snowflake":
        sf_vals = exp.Values(
            expressions=[
                exp.Tuple(expressions=[exp.Literal.number(0)]),
                exp.Tuple(expressions=[exp.Literal.number(1)]),
            ]
        )
        sf_sub = exp.Select(
            expressions=[exp.Alias(this=exp.Column(this=exp.to_identifier("column1")), alias=exp.to_identifier("_branch"))],
            from_=exp.From(this=sf_vals),
        )
        join_rhs = exp.Subquery(this=sf_sub, alias=exp.TableAlias(this=exp.to_identifier("_s")))
    else:
        join_rhs = exp.Values(
            expressions=[
                exp.Tuple(expressions=[exp.Literal.number(0)]),
                exp.Tuple(expressions=[exp.Literal.number(1)]),
            ],
            alias=exp.TableAlias(this=exp.to_identifier("_s"), columns=[exp.to_identifier("_branch")]),
        )
    new_sel = exp.Select(
        expressions=proj_exprs,
        from_=exp.From(this=f1.this.copy()),
        joins=[exp.Join(this=join_rhs, kind="CROSS")],
    )
    if ast.args.get("with_"):
        new_sel.set("with_", ast.args["with_"].copy())
    return [("collapse_repeated_cte_union_all", new_sel.sql(dialect=dialect))]


def _propose_disjoint_union_all_group_by_collapse(ast: exp.Union, dialect: str) -> list[tuple[str, str]]:
    """Collapse M-branch UNION ALL over same table with disjoint `col = lit_i` filters + GROUP BY into single scan."""
    from sqlprove.algebra import _flatten_union_all

    branches = _flatten_union_all(ast)
    if branches is None or len(branches) < 2 or ast.args.get("with_"):
        return []
    first = branches[0]
    f0 = first.args.get("from_")
    if not (f0 and isinstance(f0.this, exp.Table) and first.args.get("group") and first.args.get("where")):
        return []
    base_tbl = f0.this.name.lower()
    base_gb = [_norm_sql(g) for g in first.args["group"].expressions]
    for br in branches:
        bf = br.args.get("from_")
        if br.args.get("joins") or br.args.get("having") or br.args.get("distinct") or br.args.get("qualify"):
            return []
        if not (bf and isinstance(bf.this, exp.Table) and bf.this.name.lower() == base_tbl):
            return []
        if br.args.get("group") is None or br.args.get("where") is None:
            return []
        if [_norm_sql(g) for g in br.args["group"].expressions] != base_gb or len(br.expressions) != len(first.expressions):
            return []

    all_conjs = [_split_conjuncts(br.args["where"].this) for br in branches]
    cand_cols = [
        c.this
        for c in all_conjs[0]
        if isinstance(c, exp.EQ) and isinstance(c.this, exp.Column) and _is_non_null_literal(c.expression)
    ]
    for col_node in cand_cols:
        cc = _norm_sql(col_node)
        lits: list[exp.Expression] = []
        extras_norm: list[list[str]] = []
        extras_nodes: list[exp.Expression] = []
        ok = True
        for b_idx, conjs in enumerate(all_conjs):
            m_lit = None
            ext_n: list[str] = []
            for c in conjs:
                if isinstance(c, exp.EQ) and isinstance(c.this, exp.Column) and _norm_sql(c.this) == cc and _is_non_null_literal(c.expression) and m_lit is None:
                    m_lit = c.expression
                else:
                    ext_n.append(_norm_sql(c))
                    if b_idx == 0:
                        extras_nodes.append(c)
            if m_lit is None:
                ok = False
                break
            lits.append(m_lit)
            extras_norm.append(sorted(ext_n))
        lit_norms = [_norm_sql(x) for x in lits]
        if not (ok and len(set(lit_norms)) == len(lit_norms) and all(e == extras_norm[0] for e in extras_norm)):
            continue

        # Build single-pass projections
        new_projs: list[exp.Expression] = []
        proj_ok = True
        for ci in range(len(first.expressions)):
            e0 = first.expressions[ci]
            alias = e0.alias if isinstance(e0, exp.Alias) else None
            br_t = [br.expressions[ci].this if isinstance(br.expressions[ci], exp.Alias) else br.expressions[ci] for br in branches]
            br_n = [_norm_sql(x) for x in br_t]
            if len(set(br_n)) == 1:
                expr = br_t[0].copy()
            elif all(_is_non_null_literal(x) for x in br_t):
                expr = exp.Case(
                    this=col_node.copy(),
                    ifs=[exp.If(this=lit.copy(), true=tv.copy()) for lit, tv in zip(lits, br_t)],
                )
            else:
                proj_ok = False
                break
            new_projs.append(exp.Alias(this=expr, alias=exp.to_identifier(alias)) if alias else expr)
        if not proj_ok:
            continue

        in_pred = exp.In(this=col_node.copy(), expressions=[x.copy() for x in lits])
        where_expr = _join_conjuncts([in_pred, *extras_nodes])
        new_gb = [*[g.copy() for g in first.args["group"].expressions], col_node.copy()]
        rew = exp.Select(
            expressions=new_projs,
            from_=exp.From(this=f0.this.copy()),
            where=exp.Where(this=where_expr),
            group=exp.Group(expressions=new_gb),
        )
        return [("collapse_disjoint_union_all_group_by", rew.sql(dialect=dialect))]
    return []


def _propose_multi_cte_filtered_agg_collapse(ast: exp.Select, dialect: str) -> list[tuple[str, str]]:
    """Collapse `WITH a AS (SELECT k, SUM(x) AS s1 FROM T WHERE c1 GROUP BY k), b AS (SELECT k, SUM(y) AS s2 FROM T WHERE c2 GROUP BY k) SELECT a.k, a.s1, b.s2 FROM a LEFT JOIN b ON a.k = b.k` into single-pass conditional agg + HAVING."""
    if not ast.args.get("with_"):
        return []
    joins = list(ast.args.get("joins") or [])
    if len(joins) != 1 or (joins[0].side or "").upper() != "LEFT":
        return []
    fc = ast.args.get("from_")
    if fc is None or not isinstance(fc.this, exp.Table) or not isinstance(joins[0].this, exp.Table):
        return []
    ctes = {c.alias.lower(): c for c in ast.args["with_"].expressions if c.alias}
    a_name, b_name = fc.this.name.lower(), joins[0].this.name.lower()
    if a_name not in ctes or b_name not in ctes:
        return []
    a_sel, b_sel = ctes[a_name].this, ctes[b_name].this
    if not (isinstance(a_sel, exp.Select) and isinstance(b_sel, exp.Select)):
        return []
    if not (a_sel.args.get("group") and b_sel.args.get("group") and a_sel.args.get("where") and b_sel.args.get("where")):
        return []
    if a_sel.args.get("joins") or b_sel.args.get("joins") or a_sel.args.get("having") or b_sel.args.get("having"):
        return []
    af, bf = a_sel.args.get("from_"), b_sel.args.get("from_")
    if not (af and bf and isinstance(af.this, exp.Table) and isinstance(bf.this, exp.Table)):
        return []
    if af.this.name.lower() != bf.this.name.lower():
        return []
    # Require single group-by column matching identically
    if len(a_sel.args["group"].expressions) != 1 or len(b_sel.args["group"].expressions) != 1:
        return []
    gk_a, gk_b = a_sel.args["group"].expressions[0], b_sel.args["group"].expressions[0]
    if not (isinstance(gk_a, exp.Column) and isinstance(gk_b, exp.Column) and gk_a.name.lower() == gk_b.name.lower()):
        return []

    a_alias = (fc.this.alias or fc.this.name).lower()
    b_alias = (joins[0].this.alias or joins[0].this.name).lower()
    # Map CTE output aliases -> conditional aggregate expression
    cond_a = a_sel.args["where"].this
    cond_b = b_sel.args["where"].this

    def wrap_agg(expr: exp.Expression, cond: exp.Expression) -> exp.Expression | None:
        if isinstance(expr, exp.Sum):
            return exp.Sum(this=exp.Case(ifs=[exp.If(this=cond.copy(), true=expr.this.copy())]))
        if isinstance(expr, exp.Count):
            if isinstance(expr.this, exp.Star):
                return exp.Count(this=exp.Case(ifs=[exp.If(this=cond.copy(), true=exp.Literal.number(1))]))
            return exp.Count(this=exp.Case(ifs=[exp.If(this=cond.copy(), true=expr.this.copy())]))
        if isinstance(expr, exp.Min):
            return exp.Min(this=exp.Case(ifs=[exp.If(this=cond.copy(), true=expr.this.copy())]))
        if isinstance(expr, exp.Max):
            return exp.Max(this=exp.Case(ifs=[exp.If(this=cond.copy(), true=expr.this.copy())]))
        return None

    col_rewrites: dict[tuple[str, str], exp.Expression] = {}
    col_rewrites[(a_alias, gk_a.name.lower())] = gk_a.copy()
    for cte_al, c_sel, cond in ((a_alias, a_sel, cond_a), (b_alias, b_sel, cond_b)):
        for e in c_sel.expressions:
            if isinstance(e, exp.Alias):
                wrapped = wrap_agg(e.this, cond)
                if wrapped is not None:
                    col_rewrites[(cte_al, e.alias.lower())] = wrapped

    new_projs: list[exp.Expression] = []
    for e in ast.expressions:
        target = e.this if isinstance(e, exp.Alias) else e
        if not isinstance(target, exp.Column) or not target.table:
            return []
        key = (target.table.lower(), target.name.lower())
        if key not in col_rewrites:
            return []
        alias_name = e.alias if isinstance(e, exp.Alias) else target.name
        new_expr = col_rewrites[key].copy()
        new_projs.append(
            exp.Alias(this=new_expr, alias=exp.to_identifier(alias_name))
            if not (isinstance(new_expr, exp.Column) and new_expr.name.lower() == alias_name.lower())
            else new_expr
        )

    having_expr = exp.GT(
        this=exp.Count(this=exp.Case(ifs=[exp.If(this=cond_a.copy(), true=exp.Literal.number(1))])),
        expression=exp.Literal.number(0),
    )
    combined_where = exp.Or(this=exp.Paren(this=cond_a.copy()), expression=exp.Paren(this=cond_b.copy()))
    rew = exp.Select(
        expressions=new_projs,
        from_=exp.From(this=af.this.copy()),
        where=exp.Where(this=combined_where),
        group=exp.Group(expressions=[gk_a.copy()]),
        having=exp.Having(this=having_expr),
    )
    return [("collapse_multi_cte_filtered_agg", rew.sql(dialect=dialect))]


def propose_rewrites(sql: str, *, dialect: str = "duckdb") -> list[tuple[str, str]]:
    """Generate candidate cost-saving rewrites before formal verification."""
    ast = sqlglot.parse_one(sql, read=dialect)
    candidates: list[tuple[str, str]] = []

    if isinstance(ast, exp.Select):
        # 1. Drop DISTINCT (both with GROUP BY and over potential UNIQUE+NOT NULL PK — prover enforces!)
        if ast.args.get("distinct"):
            cloned = ast.copy()
            cloned.set("distinct", None)
            rule = "drop_redundant_distinct_with_group_by" if ast.args.get("group") else "drop_redundant_distinct_on_unique_key"
            candidates.append((rule, cloned.sql(dialect=dialect)))

        # 2. Eliminate unused LEFT JOIN (or INNER JOIN w/ FK)
        candidates.extend(_propose_dead_joins(ast, dialect))

        # 3. Cal-ITP TIDES view dead LEFT JOIN + nested DISTINCT collapse
        candidates.extend(_propose_tides_view_distinct_collapse(ast, dialect))

        # 4. Unwrap COALESCE in WHERE
        candidates.extend(_propose_coalesce_unwraps(ast, dialect))

        # 5. Split disjunctive OR -> disjoint UNION ALL
        candidates.extend(_propose_or_to_union_all(ast, dialect))

        # 6. Date/timestamp extractors -> half-open range bounds
        candidates.extend(_propose_date_extractor_to_range(ast, dialect))

        # 7. Multi-CTE filtered agg LEFT JOIN -> single-pass conditional agg + HAVING
        candidates.extend(_propose_multi_cte_filtered_agg_collapse(ast, dialect))

    elif isinstance(ast, exp.Union):
        # 8. QuickBooks 2x repeated CTE UNION ALL -> CROSS JOIN VALUES
        candidates.extend(_propose_repeated_cte_union_all_collapse(ast, dialect))
        # 9. Cal-ITP M-branch disjoint UNION ALL GROUP BY -> single pass
        candidates.extend(_propose_disjoint_union_all_group_by_collapse(ast, dialect))

    # Deduplicate candidate SQL strings while preserving order
    seen: set[str] = set()
    deduped: list[tuple[str, str]] = []
    for rule, rew_sql in candidates:
        if rew_sql not in seen:
            seen.add(rew_sql)
            deduped.append((rule, rew_sql))
    return deduped


def verify_rewrites(
    sql: str,
    schema: Schema,
    *,
    dialect: str = "duckdb",
    target: WarehouseTarget | str = WarehouseTarget.ALL,
    bound: int = 3,
    timeout_ms: int = 10_000,
    confirm_in_duckdb: bool = True,
    con: duckdb.DuckDBPyConnection | None = None,
) -> list[RewriteCandidate]:
    """Generate, formally verify, target-gate, and optionally cost-measure every candidate rewrite."""
    results: list[RewriteCandidate] = []
    orig_cost: CostMeasurement | None = None
    if con is not None:
        orig_cost = measure_duckdb_query(con, sql, dialect=dialect)

    for rule, rewritten in propose_rewrites(sql, dialect=dialect):
        ver = prove_equivalence(
            sql,
            rewritten,
            schema,
            dialect=dialect,
            bound=bound,
            timeout_ms=timeout_ms,
            confirm_in_duckdb=confirm_in_duckdb,
        )
        rew_cost: CostMeasurement | None = None
        if con is not None and ver.status in (ProofStatus.ALGEBRAICALLY_PROVEN, ProofStatus.BOUNDED_VERIFIED):
            rew_cost = measure_duckdb_query(con, rewritten, dialect=dialect)
        results.append(
            RewriteCandidate(
                rule=rule,
                rewritten_sql=rewritten,
                verification=ver,
                orig_cost=orig_cost,
                rew_cost=rew_cost,
                target_advice=evaluate_rule_for_target(rule, target),
            )
        )
    return results


def _build_local_cte_schema(
    cte_node: exp.CTE,
    prior_ctes: list[exp.CTE],
    base_schema: Schema,
) -> Schema:
    """Build a sound conservative local Schema for verifying a single CTE in isolation.

    Earlier CTEs are modeled as unconstrained relations (all columns nullable, no unique keys),
    EXCEPT single-table non-joining CTEs projecting unmodified NOT NULL/UNIQUE columns directly
    from a base table in `base_schema` (row-preserving projection/filtering/windowing).
    """
    from sqlprove.schema import ColumnSpec, TableSpec

    tables = dict(base_schema.tables)
    prior_map = {c.alias.lower(): c for c in prior_ctes if c.alias}

    # Resolve single-table non-fanout CTE inheritance in definition order
    for prev in prior_ctes:
        pname = prev.alias.lower()
        body = prev.this
        inferred_cols: dict[str, ColumnSpec] = {}
        inherited_uks: list[tuple[str, ...]] = []
        if (
            isinstance(body, exp.Select)
            and not (body.args.get("joins") or [])
            and body.args.get("group") is None
            and not list(body.find_all(exp.Unnest))
        ):
            fc = body.args.get("from_")
            if fc is not None and isinstance(fc.this, exp.Table):
                src_name = fc.this.name.lower()
                src_spec = tables.get(src_name) or next((v for k, v in tables.items() if k.lower() == src_name), None)
                if src_spec is not None:
                    # Map directly projected unmodified columns
                    direct_map: dict[str, str] = {}  # orig_col_l -> out_col_name
                    has_star = any(isinstance(e, exp.Star) or (isinstance(e, exp.Column) and isinstance(e.this, exp.Star)) for e in body.expressions)
                    if has_star:
                        for c in src_spec.columns:
                            inferred_cols[c.name.lower()] = c
                            direct_map[c.name.lower()] = c.name
                    for e in body.expressions:
                        if isinstance(e, exp.Star) or (isinstance(e, exp.Column) and isinstance(e.this, exp.Star)):
                            continue
                        target = e.this if isinstance(e, exp.Alias) else e
                        out_name = e.alias if isinstance(e, exp.Alias) else (target.name if isinstance(target, exp.Column) else None)
                        if not out_name:
                            continue
                        if isinstance(target, exp.Column) and src_spec.has_column(target.name):
                            sc = src_spec.get_column(target.name)
                            inferred_cols[out_name.lower()] = ColumnSpec(out_name, sc.dtype, src_spec.is_nullable(sc.name))
                            direct_map[sc.name.lower()] = out_name
                        else:
                            inferred_cols[out_name.lower()] = ColumnSpec(out_name, "INT", True)
                    for uk in src_spec.all_unique_constraints():
                        if uk and all(c.lower() in direct_map for c in uk):
                            inherited_uks.append(tuple(direct_map[c.lower()] for c in uk))

        # Ensure any column referenced on `pname` inside `cte_node` exists as nullable
        for col in cte_node.this.find_all(exp.Column):
            if col.name and col.name.lower() not in inferred_cols:
                inferred_cols[col.name.lower()] = ColumnSpec(col.name, "INT", True)

        if inferred_cols:
            tables[pname] = TableSpec(
                name=pname,
                columns=tuple(inferred_cols.values()),
                unique_keys=tuple(inherited_uks),
            )
    return Schema(tables=tables)


def verify_rewrites_with_ctes(
    sql: str,
    schema: Schema,
    *,
    dialect: str = "duckdb",
    target: WarehouseTarget | str = WarehouseTarget.ALL,
    bound: int = 2,
    timeout_ms: int = 5_000,
    confirm_in_duckdb: bool = True,
) -> list[RewriteCandidate]:
    """Verify both top-level rewrites and sound CTE-level rewrites (by relational bag congruence)."""
    results = verify_rewrites(
        sql,
        schema,
        dialect=dialect,
        target=target,
        bound=bound,
        timeout_ms=timeout_ms,
        confirm_in_duckdb=confirm_in_duckdb,
    )
    ast = sqlglot.parse_one(sql, read=dialect)
    with_clause = ast.args.get("with_") if isinstance(ast, (exp.Select, exp.Union)) else None
    if not with_clause:
        return results

    ctes = list(with_clause.expressions)
    for idx, cte in enumerate(ctes):
        cte_sql = cte.this.sql(dialect=dialect)
        cte_cands = propose_rewrites(cte_sql, dialect=dialect)
        if not cte_cands:
            continue
        local_schema = _build_local_cte_schema(cte, ctes[:idx], schema)
        for rule, rew_cte_sql in cte_cands:
            ver = prove_equivalence(
                cte_sql,
                rew_cte_sql,
                local_schema,
                dialect=dialect,
                bound=bound,
                timeout_ms=timeout_ms,
                confirm_in_duckdb=confirm_in_duckdb,
            )
            spliced = ast.copy()
            spliced.args["with_"].expressions[idx].set("this", sqlglot.parse_one(rew_cte_sql, read=dialect))
            full_rule = f"cte[{cte.alias}]:{rule}"
            results.append(
                RewriteCandidate(
                    rule=full_rule,
                    rewritten_sql=spliced.sql(dialect=dialect),
                    verification=ver,
                    target_advice=evaluate_rule_for_target(full_rule, target),
                )
            )
    return results


def only_verified(candidates: list[RewriteCandidate]) -> list[RewriteCandidate]:
    return [
        c
        for c in candidates
        if c.verification.status in (ProofStatus.ALGEBRAICALLY_PROVEN, ProofStatus.BOUNDED_VERIFIED)
    ]


def only_recommended(candidates: list[RewriteCandidate]) -> list[RewriteCandidate]:
    """Keep only formally verified rewrites whose target warehouse advice is RECOMMENDED (never BLOCKED/NEUTRAL)."""
    return [
        c
        for c in only_verified(candidates)
        if c.target_advice is None or c.target_advice.decision == TargetDecision.RECOMMENDED
    ]


def only_verified_and_cheaper(candidates: list[RewriteCandidate]) -> list[RewriteCandidate]:
    """Keep only formally verified rewrites that measurably reduce DuckDB time, bytes read, or intermediate bytes."""
    kept: list[RewriteCandidate] = []
    for c in only_verified(candidates):
        if c.orig_cost is None or c.rew_cost is None:
            kept.append(c)
            continue
        faster = c.rew_cost.elapsed_ms < c.orig_cost.elapsed_ms
        fewer_bytes = c.orig_cost.bytes_read > 0 and c.rew_cost.bytes_read < c.orig_cost.bytes_read
        fewer_rows = c.orig_cost.rows_scanned > 0 and c.rew_cost.rows_scanned < c.orig_cost.rows_scanned
        smaller_inter = c.orig_cost.intermediate_bytes > 0 and c.rew_cost.intermediate_bytes < c.orig_cost.intermediate_bytes
        if faster or fewer_bytes or fewer_rows or smaller_inter:
            kept.append(c)
    return kept
