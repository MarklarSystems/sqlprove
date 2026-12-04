"""Z3 SMT bounded bag-semantics + 3-valued NULL SQL equivalence checker.

Design principles:
- Fail closed: any unsupported SQL clause or non-deterministic construct raises UnsupportedSQLError.
- Exact SQL 3-valued Kleene logic for NULL predicates, comparisons, IN/NOT IN,
  CASE WHEN, COALESCE, NULLIF, BETWEEN, IS TRUE/FALSE, and outer join null-extension.
- Exact bag (multiset) semantics for SELECT, INNER/LEFT/RIGHT/FULL/CROSS JOIN,
  GROUP BY, HAVING, COUNT/COUNT(DISTINCT)/SUM/MIN/MAX, DISTINCT, UNION/UNION ALL,
  VALUES, scalar aggregate subqueries, partition window aggregates, and tie-free ROW_NUMBER/QUALIFY.
- Full schema constraints: NOT NULL, UNIQUE, PRIMARY KEY, FOREIGN KEY (MATCH SIMPLE).
- Honest status reporting: ALGEBRAICALLY_PROVEN (unbounded) vs BOUNDED_VERIFIED(bound=k).
"""

from __future__ import annotations

from dataclasses import dataclass
import datetime as dt
from enum import Enum
from typing import Any

import sqlglot
from sqlglot import exp
import z3

from sqlprove.schema import Schema, TableSpec, normalize_dtype

_EPOCH_DATE = dt.date(1970, 1, 1)
_EPOCH_DT = dt.datetime(1970, 1, 1, 0, 0, 0)
_MIN_DATE_DAYS = (dt.date(1, 1, 1) - _EPOCH_DATE).days
_MAX_DATE_DAYS = (dt.date(9999, 12, 31) - _EPOCH_DATE).days
_MIN_TS_SECS = int((dt.datetime(1, 1, 1, 0, 0, 0) - _EPOCH_DT).total_seconds())
_MAX_TS_SECS = int((dt.datetime(9999, 12, 31, 23, 59, 59) - _EPOCH_DT).total_seconds())
_MAX_SYM_ROWS = 48


class ProofStatus(str, Enum):
    ALGEBRAICALLY_PROVEN = "ALGEBRAICALLY_PROVEN"
    BOUNDED_VERIFIED = "BOUNDED_VERIFIED"
    COUNTEREXAMPLE_FOUND = "COUNTEREXAMPLE_FOUND"
    UNSUPPORTED = "UNSUPPORTED"
    UNKNOWN = "UNKNOWN"


class UnsupportedSQLError(Exception):
    """Raised when a SQL construct is outside the sound verifier fragment."""


@dataclass(frozen=True)
class SymVal:
    is_null: z3.BoolRef
    val: z3.ArithRef
    dtype: str = "INT"


@dataclass(frozen=True)
class TriBool:
    is_null: z3.BoolRef
    val: z3.BoolRef

    def is_true(self) -> z3.BoolRef:
        return z3.And(z3.Not(self.is_null), self.val)

    def is_false(self) -> z3.BoolRef:
        return z3.And(z3.Not(self.is_null), z3.Not(self.val))


@dataclass(frozen=True)
class SymRow:
    present: z3.BoolRef
    cols: tuple[tuple[str, str, SymVal], ...]  # (qualifier, col_name, value)

    def values(self) -> tuple[SymVal, ...]:
        return tuple(v for _, _, v in self.cols)

    def lookup(self, col_name: str, qualifier: str | None = None) -> SymVal:
        col_l = col_name.lower()
        if qualifier:
            q_l = qualifier.lower()
            matches = [v for q, c, v in self.cols if q == q_l and c == col_l]
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                raise UnsupportedSQLError(f"Ambiguous column {qualifier}.{col_name}")
            raise UnsupportedSQLError(f"Unknown column {qualifier}.{col_name}")
        matches = [v for _, c, v in self.cols if c == col_l]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise UnsupportedSQLError(f"Ambiguous unqualified column '{col_name}'")
        raise UnsupportedSQLError(f"Unknown column '{col_name}'")


@dataclass(frozen=True)
class VerificationResult:
    status: ProofStatus
    bound: int | None = None
    reason: str = ""
    rule_name: str | None = None
    counterexample: dict[str, list[dict[str, Any]]] | None = None
    duckdb_confirmed: bool | None = None
    duckdb_q1_rows: list[tuple[Any, ...]] | None = None
    duckdb_q2_rows: list[tuple[Any, ...]] | None = None


def _sym_eq_sql_identity(a: SymVal, b: SymVal) -> z3.BoolRef:
    """Identity equality (used for DISTINCT, GROUP BY, IS NOT DISTINCT FROM, bag counts)."""
    if a.dtype != b.dtype and a.dtype != "NULL" and b.dtype != "NULL":
        if {a.dtype, b.dtype} == {"DATE", "TIMESTAMP"}:
            av = a.val * 86400 if a.dtype == "DATE" else a.val
            bv = b.val * 86400 if b.dtype == "DATE" else b.val
            return z3.Or(
                z3.And(a.is_null, b.is_null),
                z3.And(z3.Not(a.is_null), z3.Not(b.is_null), av == bv),
            )
        raise UnsupportedSQLError(f"Incompatible types in identity comparison: {a.dtype} vs {b.dtype}")
    return z3.Or(
        z3.And(a.is_null, b.is_null),
        z3.And(z3.Not(a.is_null), z3.Not(b.is_null), a.val == b.val),
    )


def _tuple_eq(t1: tuple[SymVal, ...], t2: tuple[SymVal, ...]) -> z3.BoolRef:
    if len(t1) != len(t2):
        return z3.BoolVal(False)
    if not t1:
        return z3.BoolVal(True)
    return z3.And(*(_sym_eq_sql_identity(a, b) for a, b in zip(t1, t2)))


def _tri_not(p: TriBool) -> TriBool:
    return TriBool(is_null=p.is_null, val=z3.Not(p.val))


def _tri_and(p: TriBool, q: TriBool) -> TriBool:
    definitely_false = z3.Or(p.is_false(), q.is_false())
    definitely_true = z3.And(p.is_true(), q.is_true())
    return TriBool(
        is_null=z3.And(z3.Not(definitely_false), z3.Not(definitely_true)),
        val=definitely_true,
    )


def _tri_or(p: TriBool, q: TriBool) -> TriBool:
    definitely_true = z3.Or(p.is_true(), q.is_true())
    definitely_false = z3.And(p.is_false(), q.is_false())
    return TriBool(
        is_null=z3.And(z3.Not(definitely_true), z3.Not(definitely_false)),
        val=definitely_true,
    )


def _null_val(dtype: str = "NULL") -> SymVal:
    return SymVal(is_null=z3.BoolVal(True), val=z3.IntVal(0), dtype=dtype)


def _merge_dtypes(t1: str, t2: str) -> str:
    if t1 == "NULL":
        return t2
    if t2 == "NULL":
        return t1
    if t1 == t2:
        return t1
    if {t1, t2} == {"DATE", "TIMESTAMP"}:
        return "TIMESTAMP"
    raise UnsupportedSQLError(f"Incompatible types: {t1} vs {t2}")


def _align_pair(a: SymVal, b: SymVal) -> tuple[SymVal, SymVal, str]:
    dt_out = _merge_dtypes(a.dtype, b.dtype)
    if a.dtype == "DATE" and dt_out == "TIMESTAMP":
        a = SymVal(a.is_null, z3.If(a.is_null, 0, a.val * 86400), "TIMESTAMP")
    if b.dtype == "DATE" and dt_out == "TIMESTAMP":
        b = SymVal(b.is_null, z3.If(b.is_null, 0, b.val * 86400), "TIMESTAMP")
    if a.dtype == "NULL" and dt_out != "NULL":
        a = SymVal(a.is_null, a.val, dt_out)
    if b.dtype == "NULL" and dt_out != "NULL":
        b = SymVal(b.is_null, b.val, dt_out)
    return a, b, dt_out


def _parse_iso_date_days(s: str) -> int:
    try:
        d = dt.date.fromisoformat(s.strip()[:10])
    except ValueError as exc:
        raise UnsupportedSQLError(f"Invalid DATE literal '{s}'") from exc
    return (d - _EPOCH_DATE).days


def _parse_iso_timestamp_secs(s: str) -> int:
    raw = s.strip().replace("T", " ")
    if raw.endswith("Z"):
        raw = raw[:-1]
    elif raw.upper().endswith(" UTC"):
        raw = raw[:-4]
    try:
        if len(raw) == 10:
            parsed = dt.datetime.fromisoformat(raw + " 00:00:00")
        else:
            parsed = dt.datetime.fromisoformat(raw)
        if parsed.microsecond != 0:
            raise UnsupportedSQLError(f"Sub-second timestamp literal '{s}' is unsupported")
    except ValueError as exc:
        raise UnsupportedSQLError(f"Invalid TIMESTAMP literal '{s}'") from exc
    return int((parsed - _EPOCH_DT).total_seconds())


class _SymbolicEvaluator:
    def __init__(self, schema: Schema, bound: int, string_literals: list[str], dialect: str = "duckdb") -> None:
        self.schema = schema
        self.bound = bound
        self.dialect = dialect.lower()
        self.solver = z3.Solver()
        self.base_tables: dict[str, list[SymRow]] = {}
        self.str_to_id: dict[str, int] = {s: i for i, s in enumerate(string_literals)}
        self.id_to_str: dict[int, str] = {i: s for i, s in enumerate(string_literals)}
        self._build_base_tables()

    def _encode_string(self, s: str) -> int:
        if s not in self.str_to_id:
            idx = len(self.str_to_id)
            self.str_to_id[s] = idx
            self.id_to_str[idx] = s
        return self.str_to_id[s]

    def _decode_string(self, code: int) -> str:
        if code in self.id_to_str:
            return self.id_to_str[code]
        candidate = f"__s{code}"
        while candidate in self.str_to_id:
            candidate += "_"
        return candidate

    def _build_base_tables(self) -> None:
        for tname, tspec in self.schema.tables.items():
            rows: list[SymRow] = []
            prev_present: z3.BoolRef | None = None
            for idx in range(self.bound):
                present = z3.Bool(f"{tname}__p_{idx}")
                if prev_present is not None:
                    self.solver.add(z3.Implies(present, prev_present))
                prev_present = present

                col_entries: list[tuple[str, str, SymVal]] = []
                for col in tspec.columns:
                    is_null = z3.Bool(f"{tname}__{col.name}_null_{idx}")
                    val = z3.Int(f"{tname}__{col.name}_val_{idx}")
                    cdtype = col.canonical_dtype
                    if not tspec.is_nullable(col.name):
                        self.solver.add(z3.Implies(present, z3.Not(is_null)))
                    # Canonicalize unused/null values to shrink solver search space.
                    self.solver.add(z3.Implies(z3.Or(z3.Not(present), is_null), val == 0))
                    # Domain constraints for BOOL, DATE, TIMESTAMP
                    active_non_null = z3.And(present, z3.Not(is_null))
                    if cdtype == "BOOL":
                        self.solver.add(z3.Implies(active_non_null, z3.Or(val == 0, val == 1)))
                    elif cdtype == "DATE":
                        self.solver.add(
                            z3.Implies(active_non_null, z3.And(val >= _MIN_DATE_DAYS, val <= _MAX_DATE_DAYS))
                        )
                    elif cdtype == "TIMESTAMP":
                        self.solver.add(
                            z3.Implies(active_non_null, z3.And(val >= _MIN_TS_SECS, val <= _MAX_TS_SECS))
                        )
                    col_entries.append((tname.lower(), col.name.lower(), SymVal(is_null, val, cdtype)))
                rows.append(SymRow(present=present, cols=tuple(col_entries)))

            self._add_uniqueness_constraints(tspec, rows)
            self.base_tables[tname.lower()] = rows

        # Add FOREIGN KEY constraints after all base tables are built.
        for tname, tspec in self.schema.tables.items():
            self._add_foreign_key_constraints(tspec, self.base_tables[tname.lower()])

    def _add_uniqueness_constraints(self, tspec: TableSpec, rows: list[SymRow]) -> None:
        for key_cols in tspec.all_unique_constraints():
            for i in range(len(rows)):
                for j in range(i + 1, len(rows)):
                    ri, rj = rows[i], rows[j]
                    vals_i = [ri.lookup(c) for c in key_cols]
                    vals_j = [rj.lookup(c) for c in key_cols]
                    all_non_null = z3.And(
                        *(z3.And(z3.Not(vi.is_null), z3.Not(vj.is_null)) for vi, vj in zip(vals_i, vals_j))
                    )
                    all_equal = z3.And(*(vi.val == vj.val for vi, vj in zip(vals_i, vals_j)))
                    self.solver.add(
                        z3.Implies(z3.And(ri.present, rj.present, all_non_null), z3.Not(all_equal))
                    )

    def _add_foreign_key_constraints(self, tspec: TableSpec, rows: list[SymRow]) -> None:
        for fk in tspec.foreign_keys:
            ref_key = fk.ref_table.lower()
            if ref_key not in self.base_tables:
                raise UnsupportedSQLError(
                    f"Foreign key on '{tspec.name}' references undeclared table '{fk.ref_table}'"
                )
            ref_rows = self.base_tables[ref_key]
            for row in rows:
                fk_vals = [row.lookup(c) for c in fk.columns]
                all_fk_non_null = z3.And(*(z3.Not(v.is_null) for v in fk_vals))
                matches = []
                for rr in ref_rows:
                    ref_vals = [rr.lookup(rc) for rc in fk.ref_columns]
                    matches.append(
                        z3.And(
                            rr.present,
                            *(z3.And(z3.Not(rv.is_null), lv.val == rv.val) for lv, rv in zip(fk_vals, ref_vals)),
                        )
                    )
                exists_parent = z3.Or(*matches) if matches else z3.BoolVal(False)
                self.solver.add(z3.Implies(z3.And(row.present, all_fk_non_null), exists_parent))

    def eval_query(
        self,
        node: exp.Expression,
        ctes: dict[str, list[SymRow]] | None = None,
        outer_row: SymRow | None = None,
    ) -> list[SymRow]:
        env_ctes = dict(ctes or {})
        if isinstance(node, exp.Subquery):
            return self.eval_query(node.this, env_ctes, outer_row)

        # Evaluate WITH clause on either Union or Select root!
        with_clause = node.args.get("with_") if isinstance(node, (exp.Select, exp.Union)) else None
        if with_clause:
            if with_clause.args.get("recursive"):
                raise UnsupportedSQLError("WITH RECURSIVE is not supported")
            for cte in with_clause.expressions:
                alias = cte.alias.lower()
                cte_rows = self.eval_query(cte.this, env_ctes, outer_row)
                env_ctes[alias] = [
                    SymRow(present=r.present, cols=tuple((alias, c, v) for _, c, v in r.cols))
                    for r in cte_rows
                ]

        if isinstance(node, exp.Union):
            left_rows = self.eval_query(node.this, env_ctes, outer_row)
            right_rows = self.eval_query(node.expression, env_ctes, outer_row)
            if left_rows and right_rows and len(left_rows[0].cols) != len(right_rows[0].cols):
                raise UnsupportedSQLError("UNION branches have mismatched column counts")
            combined = self._align_union_rows(left_rows, right_rows)
            if node.args.get("distinct", True):
                return self._eval_distinct(combined)
            return combined
        if not isinstance(node, exp.Select):
            raise UnsupportedSQLError(f"Unsupported query root: {type(node).__name__}")

        # Reject unsupported clauses explicitly (fail closed).
        for clause in ("order", "limit", "offset", "windows", "laterals"):
            if node.args.get(clause):
                raise UnsupportedSQLError(f"Clause '{clause.upper()}' is not supported yet")

        rows = self._eval_from_and_joins(node, env_ctes, outer_row)

        where = node.args.get("where")
        if where is not None:
            filtered: list[SymRow] = []
            for row in rows:
                cond = self._eval_pred(where.this, row, env_ctes, outer_row)
                filtered.append(SymRow(present=z3.And(row.present, cond.is_true()), cols=row.cols))
            rows = filtered

        group = node.args.get("group")
        having = node.args.get("having")
        qualify = node.args.get("qualify")
        has_agg = any(self._contains_agg_outside_window(e) for e in node.expressions) or (having is not None)
        has_window = any(self._contains_window(e) for e in node.expressions) or (qualify is not None)

        if group is not None or has_agg:
            if has_window:
                # Aggregate first (preserving group reps + agg values), then apply windows + qualify
                rows = self._eval_group_by_with_optional_windows(node, rows, group, having, qualify, env_ctes, outer_row)
            else:
                rows = self._eval_group_by(node, rows, group, having, env_ctes, outer_row)
        elif has_window:
            rows = self._eval_projections_with_windows(node.expressions, qualify, rows, env_ctes, outer_row)
        else:
            rows = self._eval_projections(node.expressions, rows, env_ctes, outer_row)

        if node.args.get("distinct"):
            rows = self._eval_distinct(rows)

        return rows

    def _align_union_rows(self, left: list[SymRow], right: list[SymRow]) -> list[SymRow]:
        if not left or not right:
            return left + right
        merged_types = [
            _merge_dtypes(lc[2].dtype, rc[2].dtype)
            for lc, rc in zip(left[0].cols, right[0].cols)
        ]

        def cast_row(r: SymRow) -> SymRow:
            new_cols = []
            for (q, c, v), target_dt in zip(r.cols, merged_types):
                if v.dtype == "DATE" and target_dt == "TIMESTAMP":
                    v = SymVal(v.is_null, z3.If(v.is_null, 0, v.val * 86400), "TIMESTAMP")
                elif v.dtype == "NULL" and target_dt != "NULL":
                    v = SymVal(v.is_null, v.val, target_dt)
                new_cols.append((q, c, v))
            return SymRow(present=r.present, cols=tuple(new_cols))

        return [cast_row(r) for r in left] + [cast_row(r) for r in right]

    def _eval_from_and_joins(
        self,
        select: exp.Select,
        ctes: dict[str, list[SymRow]],
        outer_row: SymRow | None,
    ) -> list[SymRow]:
        from_clause = select.args.get("from_")
        if from_clause is None:
            return [SymRow(present=z3.BoolVal(True), cols=())]

        rows = self._eval_table_factor(from_clause.this, ctes, outer_row)

        for join in select.args.get("joins") or []:
            side = (join.side or "").upper()
            kind = (join.kind or "").upper()
            if side not in ("", "LEFT", "RIGHT", "FULL"):
                raise UnsupportedSQLError(f"JOIN side '{side}' is not supported")
            if kind not in ("", "INNER", "OUTER", "CROSS"):
                raise UnsupportedSQLError(f"JOIN kind '{kind}' is not supported")

            rhs_rows = self._eval_table_factor(join.this, ctes, outer_row)
            on_expr = join.args.get("on")
            using_cols = join.args.get("using") or []

            if using_cols:
                if on_expr is not None:
                    raise UnsupportedSQLError("JOIN cannot have both ON and USING")
                rows = self._eval_join_using(rows, rhs_rows, [u.name.lower() for u in using_cols], side)
                continue

            if side in ("LEFT", "RIGHT", "FULL") and on_expr is None:
                raise UnsupportedSQLError(f"{side} JOIN without ON predicate is unsupported")

            rows = self._eval_join_on(rows, rhs_rows, on_expr, side, ctes, outer_row)
        return rows

    def _eval_join_on(
        self,
        lhs_rows: list[SymRow],
        rhs_rows: list[SymRow],
        on_expr: exp.Expression | None,
        side: str,
        ctes: dict[str, list[SymRow]],
        outer_row: SymRow | None,
    ) -> list[SymRow]:
        lhs_template = lhs_rows[0].cols if lhs_rows else ()
        rhs_template = rhs_rows[0].cols if rhs_rows else ()
        if len(lhs_rows) * (len(rhs_rows) + 1) > _MAX_SYM_ROWS:
            raise UnsupportedSQLError(
                f"Join symbolic row expansion ({len(lhs_rows)}x{len(rhs_rows)}) exceeds fail-closed budget ({_MAX_SYM_ROWS})"
            )
        null_lhs = tuple((q, c, _null_val(v.dtype)) for q, c, v in lhs_template)
        null_rhs = tuple((q, c, _null_val(v.dtype)) for q, c, v in rhs_template)

        joined: list[SymRow] = []
        rhs_match_flags: list[list[z3.BoolRef]] = [[] for _ in rhs_rows]

        for lrow in lhs_rows:
            l_matches: list[z3.BoolRef] = []
            for r_idx, rrow in enumerate(rhs_rows):
                combined = SymRow(present=z3.And(lrow.present, rrow.present), cols=lrow.cols + rrow.cols)
                if on_expr is not None:
                    cond = self._eval_pred(on_expr, combined, ctes, outer_row)
                    matched = z3.And(combined.present, cond.is_true())
                else:
                    matched = combined.present
                l_matches.append(matched)
                rhs_match_flags[r_idx].append(matched)
                joined.append(SymRow(present=matched, cols=combined.cols))
            if side in ("LEFT", "FULL"):
                no_match = z3.And(*(z3.Not(m) for m in l_matches)) if l_matches else z3.BoolVal(True)
                joined.append(SymRow(present=z3.And(lrow.present, no_match), cols=lrow.cols + null_rhs))

        if side in ("RIGHT", "FULL"):
            for r_idx, rrow in enumerate(rhs_rows):
                no_match = (
                    z3.And(*(z3.Not(m) for m in rhs_match_flags[r_idx]))
                    if rhs_match_flags[r_idx]
                    else z3.BoolVal(True)
                )
                joined.append(SymRow(present=z3.And(rrow.present, no_match), cols=null_lhs + rrow.cols))
        return joined

    def _eval_join_using(
        self,
        lhs_rows: list[SymRow],
        rhs_rows: list[SymRow],
        using_cols: list[str],
        side: str,
    ) -> list[SymRow]:
        """Exact SQL JOIN USING semantics: equality on named cols + coalesced output columns."""
        lhs_template = lhs_rows[0].cols if lhs_rows else ()
        rhs_template = rhs_rows[0].cols if rhs_rows else ()
        if len(lhs_rows) * (len(rhs_rows) + 1) > _MAX_SYM_ROWS:
            raise UnsupportedSQLError(
                f"Join symbolic row expansion ({len(lhs_rows)}x{len(rhs_rows)}) exceeds fail-closed budget ({_MAX_SYM_ROWS})"
            )
        null_lhs = tuple((q, c, _null_val(v.dtype)) for q, c, v in lhs_template)
        null_rhs = tuple((q, c, _null_val(v.dtype)) for q, c, v in rhs_template)
        using_set = set(using_cols)

        def merge_cols(lcols: tuple[tuple[str, str, SymVal], ...], rcols: tuple[tuple[str, str, SymVal], ...]) -> tuple[tuple[str, str, SymVal], ...]:
            # Keep qualified entries for both sides, plus omit duplicate unqualified ambiguity on USING cols
            # by retaining LHS's entry (coalesced with RHS for RIGHT/FULL) and dropping RHS's duplicate USING col.
            out: list[tuple[str, str, SymVal]] = []
            r_by_col = {c: v for _, c, v in rcols}
            for q, c, lv in lcols:
                if c in using_set and c in r_by_col:
                    rv = r_by_col[c]
                    lv_a, rv_a, dt_out = _align_pair(lv, rv)
                    coalesced = SymVal(
                        is_null=z3.If(z3.Not(lv_a.is_null), z3.BoolVal(False), rv_a.is_null),
                        val=z3.If(z3.Not(lv_a.is_null), lv_a.val, rv_a.val),
                        dtype=dt_out,
                    )
                    out.append((q, c, coalesced))
                else:
                    out.append((q, c, lv))
            for q, c, rv in rcols:
                if c not in using_set:
                    out.append((q, c, rv))
            return tuple(out)

        joined: list[SymRow] = []
        rhs_match_flags: list[list[z3.BoolRef]] = [[] for _ in rhs_rows]
        for lrow in lhs_rows:
            l_matches: list[z3.BoolRef] = []
            for r_idx, rrow in enumerate(rhs_rows):
                eqs = []
                for uc in using_cols:
                    lv = lrow.lookup(uc)
                    rv = rrow.lookup(uc)
                    lv, rv, _ = _align_pair(lv, rv)
                    eqs.append(z3.And(z3.Not(lv.is_null), z3.Not(rv.is_null), lv.val == rv.val))
                matched = z3.And(lrow.present, rrow.present, *eqs)
                l_matches.append(matched)
                rhs_match_flags[r_idx].append(matched)
                joined.append(SymRow(present=matched, cols=merge_cols(lrow.cols, rrow.cols)))
            if side in ("LEFT", "FULL"):
                no_match = z3.And(*(z3.Not(m) for m in l_matches)) if l_matches else z3.BoolVal(True)
                joined.append(SymRow(present=z3.And(lrow.present, no_match), cols=merge_cols(lrow.cols, null_rhs)))

        if side in ("RIGHT", "FULL"):
            for r_idx, rrow in enumerate(rhs_rows):
                no_match = (
                    z3.And(*(z3.Not(m) for m in rhs_match_flags[r_idx]))
                    if rhs_match_flags[r_idx]
                    else z3.BoolVal(True)
                )
                joined.append(SymRow(present=z3.And(rrow.present, no_match), cols=merge_cols(null_lhs, rrow.cols)))
        return joined

    def _eval_table_factor(
        self,
        factor: exp.Expression,
        ctes: dict[str, list[SymRow]],
        outer_row: SymRow | None,
    ) -> list[SymRow]:
        if isinstance(factor, exp.Table):
            tname = factor.name.lower()
            alias = (factor.alias or factor.name).lower()
            if tname in ctes:
                src = ctes[tname]
            elif tname in self.base_tables:
                src = self.base_tables[tname]
            else:
                raise UnsupportedSQLError(f"Unknown table '{factor.name}' (declare it in Schema)")
            return [
                SymRow(present=r.present, cols=tuple((alias, c, v) for _, c, v in r.cols))
                for r in src
            ]
        if isinstance(factor, exp.Subquery):
            alias = (factor.alias or "__sub").lower()
            if isinstance(factor.this, exp.Values):
                return self._eval_values(factor.this, alias, factor.args.get("alias"), ctes, outer_row)
            sub_rows = self.eval_query(factor.this, ctes, outer_row)
            col_aliases = []
            tbl_alias = factor.args.get("alias")
            if isinstance(tbl_alias, exp.TableAlias) and tbl_alias.columns:
                col_aliases = [c.name.lower() for c in tbl_alias.columns]
            out_rows: list[SymRow] = []
            for r in sub_rows:
                if col_aliases:
                    if len(col_aliases) != len(r.cols):
                        raise UnsupportedSQLError("Subquery column alias count mismatch")
                    new_cols = tuple((alias, ca, v) for ca, (_, _, v) in zip(col_aliases, r.cols))
                else:
                    new_cols = tuple((alias, c, v) for _, c, v in r.cols)
                out_rows.append(SymRow(present=r.present, cols=new_cols))
            return out_rows
        if isinstance(factor, exp.Values):
            alias = (factor.alias or "__values").lower()
            return self._eval_values(factor, alias, factor.args.get("alias"), ctes, outer_row)
        raise UnsupportedSQLError(f"Unsupported FROM target: {type(factor).__name__}")

    def _eval_values(
        self,
        values_node: exp.Values,
        alias: str,
        tbl_alias: exp.Expression | None,
        ctes: dict[str, list[SymRow]],
        outer_row: SymRow | None,
    ) -> list[SymRow]:
        col_names: list[str] = []
        if isinstance(tbl_alias, exp.TableAlias) and tbl_alias.columns:
            col_names = [c.name.lower() for c in tbl_alias.columns]
        empty_row = SymRow(present=z3.BoolVal(True), cols=())
        out: list[SymRow] = []
        for tup in values_node.expressions:
            items = list(tup.expressions) if isinstance(tup, exp.Tuple) else [tup]
            cols = []
            for idx, item in enumerate(items):
                cname = col_names[idx] if idx < len(col_names) else f"col{idx + 1}"
                val = self._eval_scalar(item, empty_row, ctes, outer_row)
                cols.append((alias, cname, val))
            out.append(SymRow(present=z3.BoolVal(True), cols=tuple(cols)))
        return out

    def _eval_projections(
        self,
        projections: list[exp.Expression],
        rows: list[SymRow],
        ctes: dict[str, list[SymRow]],
        outer_row: SymRow | None,
    ) -> list[SymRow]:
        out: list[SymRow] = []
        for row in rows:
            proj_cols: list[tuple[str, str, SymVal]] = []
            for idx, expr in enumerate(projections):
                if isinstance(expr, exp.Star):
                    proj_cols.extend(row.cols)
                elif isinstance(expr, exp.Column) and isinstance(expr.this, exp.Star):
                    q = expr.table.lower()
                    proj_cols.extend((rq, rc, rv) for rq, rc, rv in row.cols if rq == q)
                elif isinstance(expr, exp.Alias):
                    val = self._eval_scalar(expr.this, row, ctes, outer_row)
                    proj_cols.append(("", expr.alias.lower(), val))
                else:
                    val = self._eval_scalar(expr, row, ctes, outer_row)
                    col_name = expr.name.lower() if isinstance(expr, exp.Column) else f"__col{idx}"
                    proj_cols.append(("", col_name, val))
            out.append(SymRow(present=row.present, cols=tuple(proj_cols)))
        return out

    def _contains_window(self, node: exp.Expression) -> bool:
        return any(isinstance(n, exp.Window) for n in node.walk())

    def _contains_agg_outside_window(self, node: exp.Expression) -> bool:
        """Return True if an AggFunc appears outside a Window (or inside a Window's arguments)."""
        for n in node.walk():
            if isinstance(n, exp.AggFunc):
                if isinstance(n.parent, exp.Window) and n.parent.this is n:
                    continue
                return True
        return False

    def _eval_window_expr(
        self,
        win: exp.Window,
        rows: list[SymRow],
        row_idx: int,
        ctes: dict[str, list[SymRow]],
        outer_row: SymRow | None,
        all_part_keys: list[tuple[SymVal, ...]],
    ) -> SymVal:
        """Evaluate a supported window function for row `row_idx`."""
        if win.args.get("spec") is not None:
            raise UnsupportedSQLError("Explicit window frame specifications (ROWS/RANGE) are not supported yet")

        cur = rows[row_idx]
        cur_pk = all_part_keys[row_idx]
        in_part = [
            z3.And(rows[j].present, _tuple_eq(all_part_keys[j], cur_pk))
            for j in range(len(rows))
        ]
        fn = win.this
        order = win.args.get("order")

        if isinstance(fn, exp.RowNumber):
            if order is None or not order.expressions:
                raise UnsupportedSQLError("ROW_NUMBER() without ORDER BY is non-deterministic")
            # Evaluate order tuples for all rows
            order_specs: list[tuple[bool, bool, list[SymVal]]] = []
            for ord_expr in order.expressions:
                desc = bool(ord_expr.args.get("desc"))
                nf_arg = ord_expr.args.get("nulls_first")
                if nf_arg is None:
                    # DuckDB defaults to NULLS LAST for both ASC and DESC
                    nulls_first = False
                else:
                    nulls_first = bool(nf_arg)
                vals = [self._eval_scalar(ord_expr.this, r, ctes, outer_row) for r in rows]
                if vals and vals[0].dtype == "STRING":
                    raise UnsupportedSQLError("ROW_NUMBER() ORDER BY on STRING column is not supported")
                order_specs.append((desc, nulls_first, vals))

            # Soundness guard: verify tie-freedom within each partition!
            self._require_row_number_tie_free(rows, all_part_keys, order_specs)

            # Strictly precedes relation between row j and row row_idx
            precedes_terms = []
            for j in range(len(rows)):
                if j == row_idx:
                    continue
                strict_before = self._order_strictly_before(j, row_idx, order_specs)
                precedes_terms.append(z3.If(z3.And(in_part[j], strict_before), 1, 0))
            rn = z3.IntVal(1) + (z3.Sum(precedes_terms) if precedes_terms else z3.IntVal(0))
            return SymVal(is_null=z3.BoolVal(False), val=rn, dtype="INT")

        if order is not None:
            raise UnsupportedSQLError(f"Ordered window aggregate '{win.sql()}' is not supported yet")

        # Unframed partition aggregate: MIN / MAX / SUM / COUNT over partition
        return self._eval_agg_func(fn, rows, in_part, ctes, outer_row)

    def _order_strictly_before(
        self,
        j: int,
        i: int,
        order_specs: list[tuple[bool, bool, list[SymVal]]],
    ) -> z3.BoolRef:
        """Return Z3 Bool: row j strictly precedes row i under lexicographic order_specs."""
        clauses = []
        prev_eqs: list[z3.BoolRef] = []
        for desc, nulls_first, vals in order_specs:
            vj, vi = vals[j], vals[i]
            vj, vi, _ = _align_pair(vj, vi)
            if nulls_first:
                null_lt = z3.And(vj.is_null, z3.Not(vi.is_null))
            else:
                null_lt = z3.And(z3.Not(vj.is_null), vi.is_null)
            val_lt = (vj.val > vi.val) if desc else (vj.val < vi.val)
            strict_k = z3.Or(null_lt, z3.And(z3.Not(vj.is_null), z3.Not(vi.is_null), val_lt))
            clauses.append(z3.And(*prev_eqs, strict_k))
            prev_eqs.append(_sym_eq_sql_identity(vj, vi))
        return z3.Or(*clauses) if clauses else z3.BoolVal(False)

    def _require_row_number_tie_free(
        self,
        rows: list[SymRow],
        part_keys: list[tuple[SymVal, ...]],
        order_specs: list[tuple[bool, bool, list[SymVal]]],
    ) -> None:
        """Fail closed if two distinct present rows in the same partition can tie on ORDER BY."""
        tie_clauses = []
        for i in range(len(rows)):
            for j in range(i + 1, len(rows)):
                same_part = _tuple_eq(part_keys[i], part_keys[j])
                same_ord = z3.And(
                    *(_sym_eq_sql_identity(vals[i], vals[j]) for _, _, vals in order_specs)
                )
                tie_clauses.append(z3.And(rows[i].present, rows[j].present, same_part, same_ord))
        if not tie_clauses:
            return
        self.solver.push()
        try:
            self.solver.add(z3.Or(*tie_clauses))
            res = self.solver.check()
            if res != z3.unsat:
                raise UnsupportedSQLError(
                    "ROW_NUMBER() ORDER BY is not provably tie-free under declared schema constraints"
                )
        finally:
            self.solver.pop()

    def _eval_scalar_with_windows(
        self,
        expr: exp.Expression,
        rows: list[SymRow],
        row_idx: int,
        win_cache: dict[int, list[SymVal]],
        ctes: dict[str, list[SymRow]],
        outer_row: SymRow | None,
    ) -> SymVal:
        if isinstance(expr, exp.Window):
            return win_cache[id(expr)][row_idx]
        if isinstance(expr, exp.Paren):
            return self._eval_scalar_with_windows(expr.this, rows, row_idx, win_cache, ctes, outer_row)
        if not self._contains_window(expr):
            return self._eval_scalar(expr, rows[row_idx], ctes, outer_row)
        if isinstance(expr, exp.Coalesce):
            args = [expr.this, *expr.expressions]
            vals = [self._eval_scalar_with_windows(a, rows, row_idx, win_cache, ctes, outer_row) for a in args]
            return self._fold_coalesce(vals)
        if isinstance(expr, (exp.Add, exp.Sub, exp.Mul)):
            a = self._eval_scalar_with_windows(expr.this, rows, row_idx, win_cache, ctes, outer_row)
            b = self._eval_scalar_with_windows(expr.expression, rows, row_idx, win_cache, ctes, outer_row)
            return self._eval_arith(expr, a, b)
        raise UnsupportedSQLError(f"Unsupported compound window expression: {expr.sql()}")

    def _eval_pred_with_windows(
        self,
        expr: exp.Expression,
        rows: list[SymRow],
        row_idx: int,
        win_cache: dict[int, list[SymVal]],
        ctes: dict[str, list[SymRow]],
        outer_row: SymRow | None,
    ) -> TriBool:
        if isinstance(expr, exp.Paren):
            return self._eval_pred_with_windows(expr.this, rows, row_idx, win_cache, ctes, outer_row)
        if not self._contains_window(expr):
            return self._eval_pred(expr, rows[row_idx], ctes, outer_row)
        if isinstance(expr, exp.Not):
            return _tri_not(self._eval_pred_with_windows(expr.this, rows, row_idx, win_cache, ctes, outer_row))
        if isinstance(expr, exp.And):
            return _tri_and(
                self._eval_pred_with_windows(expr.this, rows, row_idx, win_cache, ctes, outer_row),
                self._eval_pred_with_windows(expr.expression, rows, row_idx, win_cache, ctes, outer_row),
            )
        if isinstance(expr, exp.Or):
            return _tri_or(
                self._eval_pred_with_windows(expr.this, rows, row_idx, win_cache, ctes, outer_row),
                self._eval_pred_with_windows(expr.expression, rows, row_idx, win_cache, ctes, outer_row),
            )
        if isinstance(expr, (exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE)):
            a = self._eval_scalar_with_windows(expr.this, rows, row_idx, win_cache, ctes, outer_row)
            b = self._eval_scalar_with_windows(expr.expression, rows, row_idx, win_cache, ctes, outer_row)
            return self._eval_comparison(expr, a, b)
        raise UnsupportedSQLError(f"Unsupported QUALIFY/window predicate: {expr.sql()}")

    def _build_window_cache(
        self,
        exprs: list[exp.Expression],
        rows: list[SymRow],
        ctes: dict[str, list[SymRow]],
        outer_row: SymRow | None,
    ) -> dict[int, list[SymVal]]:
        win_cache: dict[int, list[SymVal]] = {}
        for e in exprs:
            if e is None:
                continue
            for w in e.find_all(exp.Window):
                if id(w) in win_cache:
                    continue
                part_exprs = list(w.args.get("partition_by") or [])
                all_pks = [
                    tuple(self._eval_scalar(p, r, ctes, outer_row) for p in part_exprs)
                    for r in rows
                ]
                win_cache[id(w)] = [
                    self._eval_window_expr(w, rows, idx, ctes, outer_row, all_pks)
                    for idx in range(len(rows))
                ]
        return win_cache

    def _eval_projections_with_windows(
        self,
        projections: list[exp.Expression],
        qualify: exp.Qualify | None,
        rows: list[SymRow],
        ctes: dict[str, list[SymRow]],
        outer_row: SymRow | None,
    ) -> list[SymRow]:
        win_cache = self._build_window_cache(
            [*projections, qualify.this if qualify else None], rows, ctes, outer_row
        )
        out: list[SymRow] = []
        for idx, row in enumerate(rows):
            present = row.present
            if qualify is not None:
                q_cond = self._eval_pred_with_windows(qualify.this, rows, idx, win_cache, ctes, outer_row)
                present = z3.And(present, q_cond.is_true())
            proj_cols: list[tuple[str, str, SymVal]] = []
            for col_i, expr in enumerate(projections):
                if isinstance(expr, exp.Star):
                    proj_cols.extend(row.cols)
                elif isinstance(expr, exp.Column) and isinstance(expr.this, exp.Star):
                    q = expr.table.lower()
                    proj_cols.extend((rq, rc, rv) for rq, rc, rv in row.cols if rq == q)
                elif isinstance(expr, exp.Alias):
                    val = self._eval_scalar_with_windows(expr.this, rows, idx, win_cache, ctes, outer_row)
                    proj_cols.append(("", expr.alias.lower(), val))
                else:
                    val = self._eval_scalar_with_windows(expr, rows, idx, win_cache, ctes, outer_row)
                    col_name = expr.name.lower() if isinstance(expr, exp.Column) else f"__col{col_i}"
                    proj_cols.append(("", col_name, val))
            out.append(SymRow(present=present, cols=tuple(proj_cols)))
        return out

    def _eval_group_by_with_optional_windows(
        self,
        select: exp.Select,
        rows: list[SymRow],
        group: exp.Group | None,
        having: exp.Having | None,
        qualify: exp.Qualify | None,
        ctes: dict[str, list[SymRow]],
        outer_row: SymRow | None,
    ) -> list[SymRow]:
        """Support GROUP BY followed by window functions / QUALIFY (Snowplow consent_users pattern)."""
        raise UnsupportedSQLError("Combined GROUP BY + Window in the same SELECT block is not supported yet")

    def _eval_distinct(self, rows: list[SymRow]) -> list[SymRow]:
        out: list[SymRow] = []
        for i, row in enumerate(rows):
            seen_before = [
                z3.And(rows[j].present, _tuple_eq(rows[j].values(), row.values()))
                for j in range(i)
            ]
            first_occurrence = z3.And(*(z3.Not(s) for s in seen_before)) if seen_before else z3.BoolVal(True)
            out.append(SymRow(present=z3.And(row.present, first_occurrence), cols=row.cols))
        return out

    def _resolve_group_key_exprs(self, select: exp.Select, group: exp.Group | None) -> list[exp.Expression]:
        if group is None:
            return []
        alias_map: dict[str, exp.Expression] = {}
        for e in select.expressions:
            if isinstance(e, exp.Alias):
                alias_map[e.alias.lower()] = e.this

        resolved: list[exp.Expression] = []
        for k in group.expressions:
            if isinstance(k, exp.Literal) and k.is_int:
                pos = int(k.this) - 1
                if 0 <= pos < len(select.expressions):
                    target = select.expressions[pos]
                    resolved.append(target.this if isinstance(target, exp.Alias) else target)
                    continue
                raise UnsupportedSQLError(f"GROUP BY position {pos + 1} out of range")
            if isinstance(k, exp.Column) and not k.table and k.name.lower() in alias_map:
                resolved.append(alias_map[k.name.lower()])
                continue
            resolved.append(k)
        return resolved

    def _eval_group_by(
        self,
        select: exp.Select,
        rows: list[SymRow],
        group: exp.Group | None,
        having: exp.Having | None,
        ctes: dict[str, list[SymRow]],
        outer_row: SymRow | None,
    ) -> list[SymRow]:
        key_exprs = self._resolve_group_key_exprs(select, group)
        if not key_exprs:
            # Global aggregation (1 row unless filtered out by HAVING).
            in_group = [r.present for r in rows]
            rep = rows[0] if rows else SymRow(present=z3.BoolVal(False), cols=())
            present: z3.BoolRef = z3.BoolVal(True)
            if having is not None:
                h_cond = self._eval_agg_pred(having.this, rows, in_group, rep, ctes, outer_row)
                present = h_cond.is_true()
            cols = []
            for idx, expr in enumerate(select.expressions):
                target = expr.this if isinstance(expr, exp.Alias) else expr
                name = expr.alias.lower() if isinstance(expr, exp.Alias) else f"__col{idx}"
                val = self._eval_agg_scalar(target, rows, in_group, rep, ctes, outer_row)
                cols.append(("", name, val))
            return [SymRow(present=present, cols=tuple(cols))]

        row_keys = [
            tuple(self._eval_scalar(k, r, ctes, outer_row) for k in key_exprs)
            for r in rows
        ]

        out: list[SymRow] = []
        for i, rep in enumerate(rows):
            same_as_prev = [
                z3.And(rows[j].present, _tuple_eq(row_keys[j], row_keys[i]))
                for j in range(i)
            ]
            is_group_rep = z3.And(rep.present, *(z3.Not(s) for s in same_as_prev))
            in_group = [
                z3.And(rows[j].present, _tuple_eq(row_keys[j], row_keys[i]))
                for j in range(len(rows))
            ]

            present = is_group_rep
            if having is not None:
                h_cond = self._eval_agg_pred(having.this, rows, in_group, rep, ctes, outer_row)
                present = z3.And(is_group_rep, h_cond.is_true())

            out_cols: list[tuple[str, str, SymVal]] = []
            for idx, expr in enumerate(select.expressions):
                target = expr.this if isinstance(expr, exp.Alias) else expr
                name = (
                    expr.alias.lower()
                    if isinstance(expr, exp.Alias)
                    else (target.name.lower() if isinstance(target, exp.Column) else f"__col{idx}")
                )
                val = self._eval_agg_scalar(target, rows, in_group, rep, ctes, outer_row)
                out_cols.append(("", name, val))
            out.append(SymRow(present=present, cols=tuple(out_cols)))
        return out

    def _eval_agg_func(
        self,
        expr: exp.Expression,
        rows: list[SymRow],
        in_group: list[z3.BoolRef],
        ctes: dict[str, list[SymRow]],
        outer_row: SymRow | None,
    ) -> SymVal:
        if isinstance(expr, exp.Count):
            inner = expr.this
            if isinstance(inner, exp.Star):
                cnt = z3.Sum([z3.If(flag, 1, 0) for flag in in_group]) if in_group else z3.IntVal(0)
                return SymVal(is_null=z3.BoolVal(False), val=cnt, dtype="INT")
            if isinstance(inner, exp.Distinct):
                if len(inner.expressions) != 1:
                    raise UnsupportedSQLError("Multi-column COUNT(DISTINCT a, b) is not supported yet")
                target = inner.expressions[0]
                vals = [self._eval_scalar(target, row, ctes, outer_row) for row in rows]
                terms = []
                for i, (vi, flag_i) in enumerate(zip(vals, in_group)):
                    seen_prev = [
                        z3.And(in_group[j], z3.Not(vals[j].is_null), vals[j].val == vi.val)
                        for j in range(i)
                    ]
                    first_non_null = z3.And(
                        flag_i,
                        z3.Not(vi.is_null),
                        *(z3.Not(s) for s in seen_prev),
                    )
                    terms.append(z3.If(first_non_null, 1, 0))
                cnt = z3.Sum(terms) if terms else z3.IntVal(0)
                return SymVal(is_null=z3.BoolVal(False), val=cnt, dtype="INT")
            terms = []
            for row, flag in zip(rows, in_group):
                v = self._eval_scalar(inner, row, ctes, outer_row)
                terms.append(z3.If(z3.And(flag, z3.Not(v.is_null)), 1, 0))
            cnt = z3.Sum(terms) if terms else z3.IntVal(0)
            return SymVal(is_null=z3.BoolVal(False), val=cnt, dtype="INT")

        if isinstance(expr, exp.Sum):
            terms = []
            non_null_flags = []
            for row, flag in zip(rows, in_group):
                v = self._eval_scalar(expr.this, row, ctes, outer_row)
                if v.dtype not in ("INT", "NULL"):
                    raise UnsupportedSQLError(f"SUM over non-integer type '{v.dtype}' is unsupported")
                active = z3.And(flag, z3.Not(v.is_null))
                non_null_flags.append(active)
                terms.append(z3.If(active, v.val, 0))
            any_non_null = z3.Or(*non_null_flags) if non_null_flags else z3.BoolVal(False)
            total = z3.Sum(terms) if terms else z3.IntVal(0)
            return SymVal(is_null=z3.Not(any_non_null), val=z3.If(any_non_null, total, 0), dtype="INT")

        if isinstance(expr, (exp.Min, exp.Max)):
            is_min = isinstance(expr, exp.Min)
            has_val: z3.BoolRef = z3.BoolVal(False)
            best_val: z3.ArithRef = z3.IntVal(0)
            res_dtype = "NULL"
            for row, flag in zip(rows, in_group):
                v = self._eval_scalar(expr.this, row, ctes, outer_row)
                if v.dtype == "STRING":
                    raise UnsupportedSQLError(f"{type(expr).__name__} on STRING column is unsupported")
                res_dtype = _merge_dtypes(res_dtype, v.dtype)
                active = z3.And(flag, z3.Not(v.is_null))
                better = (v.val < best_val) if is_min else (v.val > best_val)
                best_val = z3.If(active, z3.If(has_val, z3.If(better, v.val, best_val), v.val), best_val)
                has_val = z3.Or(has_val, active)
            return SymVal(is_null=z3.Not(has_val), val=z3.If(has_val, best_val, 0), dtype=res_dtype or "INT")

        raise UnsupportedSQLError(f"Unsupported aggregate expression: {expr.sql()}")

    def _eval_agg_scalar(
        self,
        expr: exp.Expression,
        rows: list[SymRow],
        in_group: list[z3.BoolRef],
        rep: SymRow,
        ctes: dict[str, list[SymRow]],
        outer_row: SymRow | None,
    ) -> SymVal:
        if isinstance(expr, exp.Paren):
            return self._eval_agg_scalar(expr.this, rows, in_group, rep, ctes, outer_row)
        if isinstance(expr, exp.AggFunc):
            return self._eval_agg_func(expr, rows, in_group, ctes, outer_row)
        if not self._contains_agg_outside_window(expr):
            return self._eval_scalar(expr, rep, ctes, outer_row)
        if isinstance(expr, exp.Neg):
            inner = self._eval_agg_scalar(expr.this, rows, in_group, rep, ctes, outer_row)
            return SymVal(inner.is_null, z3.If(inner.is_null, 0, -inner.val), inner.dtype)
        if isinstance(expr, (exp.Add, exp.Sub, exp.Mul)):
            a = self._eval_agg_scalar(expr.this, rows, in_group, rep, ctes, outer_row)
            b = self._eval_agg_scalar(expr.expression, rows, in_group, rep, ctes, outer_row)
            return self._eval_arith(expr, a, b)
        if isinstance(expr, exp.Coalesce):
            args = [expr.this, *expr.expressions]
            vals = [self._eval_agg_scalar(a, rows, in_group, rep, ctes, outer_row) for a in args]
            return self._fold_coalesce(vals)
        if isinstance(expr, exp.Case):
            return self._eval_case_generic(
                expr,
                eval_s=lambda e: self._eval_agg_scalar(e, rows, in_group, rep, ctes, outer_row),
                eval_p=lambda e: self._eval_agg_pred(e, rows, in_group, rep, ctes, outer_row),
            )
        raise UnsupportedSQLError(f"Unsupported aggregate scalar expression: {expr.sql()}")

    def _eval_agg_pred(
        self,
        expr: exp.Expression,
        rows: list[SymRow],
        in_group: list[z3.BoolRef],
        rep: SymRow,
        ctes: dict[str, list[SymRow]],
        outer_row: SymRow | None,
    ) -> TriBool:
        if isinstance(expr, exp.Paren):
            return self._eval_agg_pred(expr.this, rows, in_group, rep, ctes, outer_row)
        if not self._contains_agg_outside_window(expr):
            return self._eval_pred(expr, rep, ctes, outer_row)
        if isinstance(expr, exp.Not):
            return _tri_not(self._eval_agg_pred(expr.this, rows, in_group, rep, ctes, outer_row))
        if isinstance(expr, exp.And):
            return _tri_and(
                self._eval_agg_pred(expr.this, rows, in_group, rep, ctes, outer_row),
                self._eval_agg_pred(expr.expression, rows, in_group, rep, ctes, outer_row),
            )
        if isinstance(expr, exp.Or):
            return _tri_or(
                self._eval_agg_pred(expr.this, rows, in_group, rep, ctes, outer_row),
                self._eval_agg_pred(expr.expression, rows, in_group, rep, ctes, outer_row),
            )
        if isinstance(expr, exp.Is) and isinstance(expr.expression, exp.Null):
            lhs = self._eval_agg_scalar(expr.this, rows, in_group, rep, ctes, outer_row)
            return TriBool(is_null=z3.BoolVal(False), val=lhs.is_null)
        if isinstance(expr, (exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE)):
            a = self._eval_agg_scalar(expr.this, rows, in_group, rep, ctes, outer_row)
            b = self._eval_agg_scalar(expr.expression, rows, in_group, rep, ctes, outer_row)
            return self._eval_comparison(expr, a, b)
        raise UnsupportedSQLError(f"Unsupported HAVING predicate: {expr.sql()}")

    def _lookup_with_outer(self, col: exp.Column, row: SymRow, outer_row: SymRow | None) -> SymVal:
        qualifier = col.table or None
        try:
            return row.lookup(col.name, qualifier)
        except UnsupportedSQLError:
            if outer_row is not None:
                return outer_row.lookup(col.name, qualifier)
            raise

    def _fold_coalesce(self, vals: list[SymVal]) -> SymVal:
        res_dt = "NULL"
        for v in vals:
            res_dt = _merge_dtypes(res_dt, v.dtype)
        acc = _null_val(res_dt)
        for v in reversed(vals):
            v_a, acc_a, dt_out = _align_pair(v, acc)
            acc = SymVal(
                is_null=z3.If(z3.Not(v_a.is_null), z3.BoolVal(False), acc_a.is_null),
                val=z3.If(z3.Not(v_a.is_null), v_a.val, acc_a.val),
                dtype=dt_out,
            )
        return acc

    def _eval_arith(self, expr: exp.Expression, a: SymVal, b: SymVal) -> SymVal:
        if a.dtype not in ("INT", "NULL") or b.dtype not in ("INT", "NULL"):
            raise UnsupportedSQLError(f"Arithmetic only supported on INT (got {a.dtype}, {b.dtype})")
        null = z3.Or(a.is_null, b.is_null)
        if isinstance(expr, exp.Add):
            res = a.val + b.val
        elif isinstance(expr, exp.Sub):
            res = a.val - b.val
        elif isinstance(expr, exp.Mul):
            res = a.val * b.val
        else:
            raise UnsupportedSQLError(f"Unsupported arithmetic: {type(expr).__name__}")
        return SymVal(is_null=null, val=z3.If(null, 0, res), dtype="INT")

    def _eval_case_generic(self, expr: exp.Case, eval_s, eval_p) -> SymVal:
        default = expr.args.get("default")
        acc = eval_s(default) if default is not None else _null_val("NULL")
        if expr.this is not None:
            # Simple CASE <base> WHEN <cand> THEN <then_v> ...
            base_v = eval_s(expr.this)
            for if_node in reversed(expr.args.get("ifs") or []):
                cand_v = eval_s(if_node.this)
                ba, ca, _ = _align_pair(base_v, cand_v)
                cond = z3.And(z3.Not(ba.is_null), z3.Not(ca.is_null), ba.val == ca.val)
                then_v = eval_s(if_node.args["true"])
                tv, acc_a, dt_out = _align_pair(then_v, acc)
                acc = SymVal(
                    is_null=z3.If(cond, tv.is_null, acc_a.is_null),
                    val=z3.If(cond, tv.val, acc_a.val),
                    dtype=dt_out,
                )
            return acc
        for if_node in reversed(expr.args.get("ifs") or []):
            cond = eval_p(if_node.this).is_true()
            then_v = eval_s(if_node.args["true"])
            tv, acc_a, dt_out = _align_pair(then_v, acc)
            acc = SymVal(
                is_null=z3.If(cond, tv.is_null, acc_a.is_null),
                val=z3.If(cond, tv.val, acc_a.val),
                dtype=dt_out,
            )
        return acc

    def _eval_comparison(self, expr: exp.Expression, a: SymVal, b: SymVal) -> TriBool:
        a, b, dt_out = _align_pair(a, b)
        if dt_out == "STRING" and isinstance(expr, (exp.LT, exp.LTE, exp.GT, exp.GTE)):
            raise UnsupportedSQLError(f"Ordering comparison '{type(expr).__name__}' on STRING is unsupported")
        if dt_out == "BOOL" and isinstance(expr, (exp.LT, exp.LTE, exp.GT, exp.GTE)):
            raise UnsupportedSQLError(f"Ordering comparison '{type(expr).__name__}' on BOOL is unsupported")
        null = z3.Or(a.is_null, b.is_null)
        if isinstance(expr, exp.EQ):
            cmp = a.val == b.val
        elif isinstance(expr, exp.NEQ):
            cmp = a.val != b.val
        elif isinstance(expr, exp.LT):
            cmp = a.val < b.val
        elif isinstance(expr, exp.LTE):
            cmp = a.val <= b.val
        elif isinstance(expr, exp.GT):
            cmp = a.val > b.val
        elif isinstance(expr, exp.GTE):
            cmp = a.val >= b.val
        else:
            raise UnsupportedSQLError(f"Unsupported comparison: {type(expr).__name__}")
        return TriBool(is_null=null, val=z3.And(z3.Not(null), cmp))

    def _eval_scalar(
        self,
        expr: exp.Expression,
        row: SymRow,
        ctes: dict[str, list[SymRow]],
        outer_row: SymRow | None,
    ) -> SymVal:
        if isinstance(expr, exp.Paren):
            return self._eval_scalar(expr.this, row, ctes, outer_row)
        if isinstance(expr, exp.Column):
            return self._lookup_with_outer(expr, row, outer_row)
        if isinstance(expr, exp.Null):
            return _null_val("NULL")
        if isinstance(expr, exp.Boolean):
            return SymVal(is_null=z3.BoolVal(False), val=z3.IntVal(1 if expr.this else 0), dtype="BOOL")
        if isinstance(expr, exp.Literal):
            if expr.is_int:
                return SymVal(is_null=z3.BoolVal(False), val=z3.IntVal(int(expr.this)), dtype="INT")
            if expr.is_string:
                code = self._encode_string(str(expr.this))
                return SymVal(is_null=z3.BoolVal(False), val=z3.IntVal(code), dtype="STRING")
            raise UnsupportedSQLError(f"Unsupported literal type: {expr.sql()}")
        if isinstance(expr, exp.Cast):
            target_dt = normalize_dtype(expr.to.sql())
            if isinstance(expr.this, exp.Literal) and expr.this.is_string:
                if target_dt == "DATE":
                    return SymVal(z3.BoolVal(False), z3.IntVal(_parse_iso_date_days(str(expr.this.this))), "DATE")
                if target_dt == "TIMESTAMP":
                    return SymVal(
                        z3.BoolVal(False), z3.IntVal(_parse_iso_timestamp_secs(str(expr.this.this))), "TIMESTAMP"
                    )
                if target_dt == "STRING":
                    return self._eval_scalar(expr.this, row, ctes, outer_row)
            inner = self._eval_scalar(expr.this, row, ctes, outer_row)
            if inner.dtype == target_dt:
                return inner
            if inner.dtype == "TIMESTAMP" and target_dt == "DATE":
                return SymVal(inner.is_null, z3.If(inner.is_null, 0, inner.val / 86400), "DATE")
            if inner.dtype == "DATE" and target_dt == "TIMESTAMP":
                return SymVal(inner.is_null, z3.If(inner.is_null, 0, inner.val * 86400), "TIMESTAMP")
            if inner.dtype == "NULL":
                return _null_val(target_dt)
            raise UnsupportedSQLError(f"Unsupported CAST from {inner.dtype} to {target_dt}: {expr.sql()}")
        if isinstance(expr, (exp.TimestampTrunc, exp.DateTrunc)):
            inner = self._eval_scalar(expr.this, row, ctes, outer_row)
            unit_node = expr.args.get("unit")
            unit = (unit_node.name if unit_node is not None else "").upper()
            if inner.dtype == "TIMESTAMP" and unit == "DAY":
                trunc = (inner.val / 86400) * 86400
                return SymVal(inner.is_null, z3.If(inner.is_null, 0, trunc), "TIMESTAMP")
            if inner.dtype == "TIMESTAMP" and unit == "HOUR":
                trunc = (inner.val / 3600) * 3600
                return SymVal(inner.is_null, z3.If(inner.is_null, 0, trunc), "TIMESTAMP")
            if inner.dtype == "DATE" and unit == "DAY":
                return inner
            raise UnsupportedSQLError(f"Unsupported DATE_TRUNC/TIMESTAMP_TRUNC unit '{unit}' on {inner.dtype}")
        if isinstance(expr, exp.Neg):
            inner = self._eval_scalar(expr.this, row, ctes, outer_row)
            if inner.dtype not in ("INT", "NULL"):
                raise UnsupportedSQLError(f"Unary negation unsupported on {inner.dtype}")
            return SymVal(is_null=inner.is_null, val=z3.If(inner.is_null, 0, -inner.val), dtype="INT")
        if isinstance(expr, (exp.Add, exp.Sub, exp.Mul)):
            a = self._eval_scalar(expr.this, row, ctes, outer_row)
            b = self._eval_scalar(expr.expression, row, ctes, outer_row)
            return self._eval_arith(expr, a, b)
        if isinstance(expr, exp.Coalesce):
            args = [expr.this, *expr.expressions]
            vals = [self._eval_scalar(a, row, ctes, outer_row) for a in args]
            return self._fold_coalesce(vals)
        if isinstance(expr, exp.Nullif):
            a = self._eval_scalar(expr.this, row, ctes, outer_row)
            b = self._eval_scalar(expr.expression, row, ctes, outer_row)
            a, b, dt_out = _align_pair(a, b)
            eq = z3.And(z3.Not(a.is_null), z3.Not(b.is_null), a.val == b.val)
            return SymVal(is_null=z3.Or(a.is_null, eq), val=z3.If(z3.Or(a.is_null, eq), 0, a.val), dtype=dt_out)
        if isinstance(expr, exp.Case):
            return self._eval_case_generic(
                expr,
                eval_s=lambda e: self._eval_scalar(e, row, ctes, outer_row),
                eval_p=lambda e: self._eval_pred(e, row, ctes, outer_row),
            )
        if isinstance(expr, exp.Subquery):
            # Soundness: allow ONLY guaranteed-1-row global-aggregate scalar subqueries!
            inner_q = expr.this
            if (
                isinstance(inner_q, exp.Select)
                and inner_q.args.get("group") is None
                and inner_q.args.get("having") is None
                and len(inner_q.expressions) == 1
                and self._contains_agg_outside_window(inner_q.expressions[0])
            ):
                sub_rows = self.eval_query(inner_q, ctes, outer_row=row)
                if len(sub_rows) == 1 and len(sub_rows[0].cols) == 1:
                    r0 = sub_rows[0]
                    v0 = r0.values()[0]
                    return SymVal(
                        is_null=z3.Or(z3.Not(r0.present), v0.is_null),
                        val=z3.If(z3.And(r0.present, z3.Not(v0.is_null)), v0.val, 0),
                        dtype=v0.dtype,
                    )
            raise UnsupportedSQLError("Scalar subquery only supported for single-row global aggregates")
        # Predicate used in scalar position (e.g. SELECT x IS NOT NULL AS flag)
        if isinstance(expr, (exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE, exp.Is, exp.Not, exp.And, exp.Or, exp.In, exp.Exists, exp.NullSafeEQ, exp.Between)):
            tb = self._eval_pred(expr, row, ctes, outer_row)
            return SymVal(is_null=tb.is_null, val=z3.If(tb.is_true(), 1, 0), dtype="BOOL")
        raise UnsupportedSQLError(f"Unsupported scalar expression: {type(expr).__name__} ({expr.sql()})")

    def _eval_pred(
        self,
        expr: exp.Expression,
        row: SymRow,
        ctes: dict[str, list[SymRow]],
        outer_row: SymRow | None,
    ) -> TriBool:
        if isinstance(expr, exp.Paren):
            return self._eval_pred(expr.this, row, ctes, outer_row)
        if isinstance(expr, exp.Boolean):
            return TriBool(is_null=z3.BoolVal(False), val=z3.BoolVal(bool(expr.this)))
        if isinstance(expr, exp.Not):
            return _tri_not(self._eval_pred(expr.this, row, ctes, outer_row))
        if isinstance(expr, exp.And):
            return _tri_and(
                self._eval_pred(expr.this, row, ctes, outer_row),
                self._eval_pred(expr.expression, row, ctes, outer_row),
            )
        if isinstance(expr, exp.Or):
            return _tri_or(
                self._eval_pred(expr.this, row, ctes, outer_row),
                self._eval_pred(expr.expression, row, ctes, outer_row),
            )
        if isinstance(expr, exp.Is):
            if isinstance(expr.expression, exp.Null):
                lhs = self._eval_scalar(expr.this, row, ctes, outer_row)
                return TriBool(is_null=z3.BoolVal(False), val=lhs.is_null)
            if isinstance(expr.expression, exp.Boolean):
                lhs_tb = self._eval_pred(expr.this, row, ctes, outer_row)
                want_true = bool(expr.expression.this)
                return TriBool(
                    is_null=z3.BoolVal(False),
                    val=lhs_tb.is_true() if want_true else lhs_tb.is_false(),
                )
            raise UnsupportedSQLError(f"Unsupported IS predicate: {expr.sql()}")
        if isinstance(expr, exp.NullSafeEQ):
            a = self._eval_scalar(expr.this, row, ctes, outer_row)
            b = self._eval_scalar(expr.expression, row, ctes, outer_row)
            return TriBool(is_null=z3.BoolVal(False), val=_sym_eq_sql_identity(a, b))
        if isinstance(expr, exp.Between):
            v = self._eval_scalar(expr.this, row, ctes, outer_row)
            lo = self._eval_scalar(expr.args["low"], row, ctes, outer_row)
            hi = self._eval_scalar(expr.args["high"], row, ctes, outer_row)
            return _tri_and(
                self._eval_comparison(exp.GTE(), v, lo),
                self._eval_comparison(exp.LTE(), v, hi),
            )
        if isinstance(expr, (exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE)):
            a = self._eval_scalar(expr.this, row, ctes, outer_row)
            b = self._eval_scalar(expr.expression, row, ctes, outer_row)
            return self._eval_comparison(expr, a, b)
        if isinstance(expr, exp.Exists):
            sub_rows = self.eval_query(expr.this, ctes, outer_row=row)
            any_row = z3.Or(*(r.present for r in sub_rows)) if sub_rows else z3.BoolVal(False)
            return TriBool(is_null=z3.BoolVal(False), val=any_row)
        if isinstance(expr, exp.In):
            lhs = self._eval_scalar(expr.this, row, ctes, outer_row)
            sub_query = expr.args.get("query")
            if sub_query is not None:
                sub_rows = self.eval_query(sub_query, ctes, outer_row=row)
                if sub_rows and len(sub_rows[0].cols) != 1:
                    raise UnsupportedSQLError("IN subquery must project exactly 1 column")
                cand_pairs = [(r.present, r.values()[0]) for r in sub_rows]
            else:
                cand_pairs = [
                    (z3.BoolVal(True), self._eval_scalar(item, row, ctes, outer_row))
                    for item in expr.expressions
                ]
            if not cand_pairs:
                return TriBool(is_null=z3.BoolVal(False), val=z3.BoolVal(False))
            aligned_pairs = []
            for p, v in cand_pairs:
                la, va, _ = _align_pair(lhs, v)
                aligned_pairs.append((p, la, va))
            any_present = z3.Or(*(p for p, _, _ in aligned_pairs))
            any_true = z3.Or(
                *(z3.And(p, z3.Not(la.is_null), z3.Not(va.is_null), la.val == va.val) for p, la, va in aligned_pairs)
            )
            all_definite_neq = z3.And(
                z3.Not(lhs.is_null),
                *(z3.Implies(p, z3.And(z3.Not(va.is_null), la.val != va.val)) for p, la, va in aligned_pairs),
            )
            definitely_false = z3.Or(z3.Not(any_present), all_definite_neq)
            return TriBool(
                is_null=z3.And(z3.Not(any_true), z3.Not(definitely_false)),
                val=any_true,
            )
        # Bare boolean scalar expression in predicate position (e.g. WHERE is_default, WHERE COALESCE(is_deleted, FALSE))
        if isinstance(expr, (exp.Column, exp.Coalesce, exp.Case, exp.Nullif)):
            sv = self._eval_scalar(expr, row, ctes, outer_row)
            if sv.dtype == "BOOL":
                return TriBool(is_null=sv.is_null, val=sv.val != 0)
            raise UnsupportedSQLError(f"Non-boolean expression '{expr.sql()}' (type={sv.dtype}) used as predicate")
        raise UnsupportedSQLError(f"Unsupported predicate: {type(expr).__name__} ({expr.sql()})")

    def extract_model(self, model: z3.ModelRef) -> dict[str, list[dict[str, Any]]]:
        extracted: dict[str, list[dict[str, Any]]] = {}
        for tname, tspec in self.schema.tables.items():
            table_rows: list[dict[str, Any]] = []
            for sym_row in self.base_tables[tname.lower()]:
                if not z3.is_true(model.eval(sym_row.present, model_completion=True)):
                    continue
                rec: dict[str, Any] = {}
                for col in tspec.columns:
                    sv = sym_row.lookup(col.name)
                    if z3.is_true(model.eval(sv.is_null, model_completion=True)):
                        rec[col.name] = None
                    else:
                        raw_int = model.eval(sv.val, model_completion=True).as_long()
                        cdtype = col.canonical_dtype
                        if cdtype == "BOOL":
                            rec[col.name] = bool(raw_int)
                        elif cdtype == "STRING":
                            rec[col.name] = self._decode_string(raw_int)
                        elif cdtype == "DATE":
                            rec[col.name] = (_EPOCH_DATE + dt.timedelta(days=raw_int)).isoformat()
                        elif cdtype == "TIMESTAMP":
                            rec[col.name] = (_EPOCH_DT + dt.timedelta(seconds=raw_int)).isoformat(sep=" ")
                        else:
                            rec[col.name] = raw_int
                table_rows.append(rec)
            extracted[tname] = table_rows
        return extracted


def _collect_string_literals(*asts: exp.Expression) -> list[str]:
    lits: set[str] = set()
    for a in asts:
        for lit in a.find_all(exp.Literal):
            if lit.is_string:
                lits.add(str(lit.this))
    return sorted(lits)


def prove_equivalence(
    q1_sql: str,
    q2_sql: str,
    schema: Schema,
    *,
    dialect: str = "duckdb",
    bound: int = 3,
    timeout_ms: int = 10_000,
    confirm_in_duckdb: bool = True,
    use_algebraic: bool = True,
) -> VerificationResult:
    """Check bag-equivalence of q1 and q2 under 3-valued NULL logic and schema constraints.

    Tier 1: Unbounded sound algebraic proof (ALGEBRAICALLY_PROVEN) when enabled and preconditions strictly hold.
    Tier 2: Bounded Z3 SMT bag-semantics verification up to `bound` rows/table (BOUNDED_VERIFIED / COUNTEREXAMPLE_FOUND).
    Fails closed (UNSUPPORTED / UNKNOWN) on any unsupported construct.
    """
    try:
        ast1 = sqlglot.parse_one(q1_sql, read=dialect)
        ast2 = sqlglot.parse_one(q2_sql, read=dialect)
    except Exception as exc:
        return VerificationResult(status=ProofStatus.UNSUPPORTED, reason=f"Parse error: {exc}")

    if use_algebraic:
        try:
            from sqlprove.algebra import try_algebraic_proof
        except ImportError:
            try_algebraic_proof = None
        if try_algebraic_proof is not None:
            alg_res = try_algebraic_proof(ast1, ast2, schema)
            if alg_res is not None:
                return alg_res

    string_lits = _collect_string_literals(ast1, ast2)
    ev = _SymbolicEvaluator(schema=schema, bound=bound, string_literals=string_lits, dialect=dialect)
    ev.solver.set("timeout", timeout_ms)

    try:
        rows1 = ev.eval_query(ast1)
        rows2 = ev.eval_query(ast2)
    except UnsupportedSQLError as exc:
        return VerificationResult(status=ProofStatus.UNSUPPORTED, reason=str(exc))

    if len(rows1) > _MAX_SYM_ROWS or len(rows2) > _MAX_SYM_ROWS:
        return VerificationResult(
            status=ProofStatus.UNSUPPORTED,
            reason=f"Symbolic output row count ({len(rows1)}, {len(rows2)}) exceeds fail-closed budget ({_MAX_SYM_ROWS})",
        )

    if rows1 and rows2 and len(rows1[0].cols) != len(rows2[0].cols):
        return VerificationResult(
            status=ProofStatus.COUNTEREXAMPLE_FOUND,
            bound=bound,
            reason=f"Output arity mismatch: {len(rows1[0].cols)} vs {len(rows2[0].cols)}",
        )

    def _bag_count(rows: list[SymRow], target: tuple[SymVal, ...]) -> z3.ArithRef:
        if not rows:
            return z3.IntVal(0)
        return z3.Sum([z3.If(z3.And(r.present, _tuple_eq(r.values(), target)), 1, 0) for r in rows])

    try:
        diff_clauses = [
            z3.And(r.present, _bag_count(rows1, r.values()) != _bag_count(rows2, r.values()))
            for r in (rows1 + rows2)
        ]
    except UnsupportedSQLError as exc:
        return VerificationResult(status=ProofStatus.UNSUPPORTED, reason=str(exc))

    if not diff_clauses:
        return VerificationResult(status=ProofStatus.BOUNDED_VERIFIED, bound=bound, reason="Both queries always empty")

    ev.solver.add(z3.Or(*diff_clauses))
    check = ev.solver.check()

    if check == z3.unsat:
        return VerificationResult(
            status=ProofStatus.BOUNDED_VERIFIED,
            bound=bound,
            reason=f"No counterexample exists for any database up to {bound} rows/table",
        )
    if check == z3.unknown:
        return VerificationResult(
            status=ProofStatus.UNKNOWN,
            bound=bound,
            reason=f"Z3 returned unknown ({ev.solver.reason_unknown()})",
        )

    counterexample = ev.extract_model(ev.solver.model())
    confirmed = None
    out1 = None
    out2 = None
    if confirm_in_duckdb:
        from sqlprove.fuzzer import confirm_counterexample_in_duckdb

        confirmed, out1, out2 = confirm_counterexample_in_duckdb(
            q1_sql, q2_sql, schema, counterexample, dialect=dialect
        )

    return VerificationResult(
        status=ProofStatus.COUNTEREXAMPLE_FOUND,
        bound=bound,
        reason="Found concrete database where queries return different multisets",
        counterexample=counterexample,
        duckdb_confirmed=confirmed,
        duckdb_q1_rows=out1,
        duckdb_q2_rows=out2,
    )
