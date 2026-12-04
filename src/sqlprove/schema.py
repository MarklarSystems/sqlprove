"""Schema definitions, integrity constraints (NOT NULL, UNIQUE, PK, FK), and dbt schema.yml ingestion."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from typing import Any


def normalize_dtype(dtype: str) -> str:
    """Normalize SQL/schema type names to canonical verifier domains."""
    u = dtype.strip().upper()
    if u in ("INT", "INT64", "INTEGER", "BIGINT", "SMALLINT", "TINYINT", "NUMBER", "NUMERIC"):
        return "INT"
    if u in ("BOOL", "BOOLEAN"):
        return "BOOL"
    if u in ("STRING", "VARCHAR", "TEXT", "CHAR", "NVARCHAR"):
        return "STRING"
    if u == "DATE":
        return "DATE"
    if u in ("TIMESTAMP", "TIMESTAMPTZ", "DATETIME", "TIMESTAMP_NTZ", "TIMESTAMPNTZ", "TIMESTAMP_LTZ", "TIMESTAMPLTZ"):
        return "TIMESTAMP"
    return u


@dataclass(frozen=True)
class ColumnSpec:
    name: str
    dtype: str = "INT"
    nullable: bool = True

    @property
    def canonical_dtype(self) -> str:
        return normalize_dtype(self.dtype)


@dataclass(frozen=True)
class ForeignKeySpec:
    columns: tuple[str, ...]
    ref_table: str
    ref_columns: tuple[str, ...]


@dataclass(frozen=True)
class TableSpec:
    name: str
    columns: tuple[ColumnSpec, ...]
    unique_keys: tuple[tuple[str, ...], ...] = ()
    primary_key: tuple[str, ...] = ()
    foreign_keys: tuple[ForeignKeySpec, ...] = ()

    @property
    def column_names(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.columns)

    def get_column(self, name: str) -> ColumnSpec:
        lower = name.lower()
        for col in self.columns:
            if col.name.lower() == lower:
                return col
        raise KeyError(f"Column '{name}' not found in table '{self.name}'")

    def has_column(self, name: str) -> bool:
        lower = name.lower()
        return any(c.name.lower() == lower for c in self.columns)

    def all_unique_constraints(self) -> tuple[tuple[str, ...], ...]:
        constraints = list(self.unique_keys)
        if self.primary_key and self.primary_key not in constraints:
            constraints.append(self.primary_key)
        return tuple(constraints)

    def is_nullable(self, col_name: str) -> bool:
        lower = col_name.lower()
        if any(pk.lower() == lower for pk in self.primary_key):
            return False
        return self.get_column(col_name).nullable

    def has_unique_subset(self, cols: set[str]) -> tuple[str, ...] | None:
        """Return a UNIQUE/PK constraint whose columns are all in `cols` (case-insensitive)."""
        cols_l = {c.lower() for c in cols}
        for uk in self.all_unique_constraints():
            if uk and all(c.lower() in cols_l for c in uk):
                return uk
        return None

    def has_non_null_unique_subset(self, cols: set[str]) -> tuple[str, ...] | None:
        """Return a UNIQUE/PK constraint covered by `cols` where every key column is NOT NULL."""
        cols_l = {c.lower() for c in cols}
        for uk in self.all_unique_constraints():
            if uk and all(c.lower() in cols_l and not self.is_nullable(c) for c in uk):
                return uk
        return None


@dataclass(frozen=True)
class DbtModelConstraints:
    """Integrity constraints extracted from dbt schema.yml tests for a single model."""

    model_name: str
    not_null_columns: tuple[str, ...] = ()
    unique_keys: tuple[tuple[str, ...], ...] = ()
    foreign_keys: tuple[ForeignKeySpec, ...] = ()


@dataclass(frozen=True)
class Schema:
    tables: dict[str, TableSpec] = field(default_factory=dict)

    def get_table(self, name: str) -> TableSpec:
        lower = name.lower()
        for tname, spec in self.tables.items():
            if tname.lower() == lower:
                return spec
        raise KeyError(f"Table '{name}' not found in schema")

    def has_table(self, name: str) -> bool:
        lower = name.lower()
        return any(tname.lower() == lower for tname in self.tables)

    def with_dbt_constraints(self, dbt_constraints: dict[str, DbtModelConstraints]) -> Schema:
        """Overlay dbt schema.yml tests (not_null, unique, relationships) onto existing tables."""
        updated: dict[str, TableSpec] = {}
        by_lower = {k.lower(): v for k, v in dbt_constraints.items()}
        for tname, tspec in self.tables.items():
            dc = by_lower.get(tname.lower())
            if dc is None:
                updated[tname] = tspec
                continue
            nn_set = {c.lower() for c in dc.not_null_columns}
            new_cols = tuple(
                ColumnSpec(
                    name=c.name,
                    dtype=c.dtype,
                    nullable=False if c.name.lower() in nn_set else c.nullable,
                )
                for c in tspec.columns
            )
            existing_uks = {tuple(x.lower() for x in uk) for uk in tspec.unique_keys}
            new_uks = list(tspec.unique_keys)
            for uk in dc.unique_keys:
                if all(tspec.has_column(c) for c in uk):
                    uk_l = tuple(c.lower() for c in uk)
                    if uk_l not in existing_uks:
                        new_uks.append(tuple(tspec.get_column(c).name for c in uk))
                        existing_uks.add(uk_l)
            new_fks = list(tspec.foreign_keys)
            existing_fks = {
                (tuple(c.lower() for c in fk.columns), fk.ref_table.lower(), tuple(c.lower() for c in fk.ref_columns))
                for fk in new_fks
            }
            for fk in dc.foreign_keys:
                if all(tspec.has_column(c) for c in fk.columns) and self.has_table(fk.ref_table):
                    ref_spec = self.get_table(fk.ref_table)
                    if all(ref_spec.has_column(c) for c in fk.ref_columns):
                        sig = (
                            tuple(c.lower() for c in fk.columns),
                            ref_spec.name.lower(),
                            tuple(c.lower() for c in fk.ref_columns),
                        )
                        if sig not in existing_fks:
                            new_fks.append(
                                ForeignKeySpec(
                                    columns=tuple(tspec.get_column(c).name for c in fk.columns),
                                    ref_table=ref_spec.name,
                                    ref_columns=tuple(ref_spec.get_column(c).name for c in fk.ref_columns),
                                )
                            )
                            existing_fks.add(sig)
            updated[tname] = TableSpec(
                name=tspec.name,
                columns=new_cols,
                unique_keys=tuple(new_uks),
                primary_key=tspec.primary_key,
                foreign_keys=tuple(new_fks),
            )
        return Schema(tables=updated)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Schema:
        tables: dict[str, TableSpec] = {}
        for tname, tdef in raw.get("tables", {}).items():
            cols = []
            for cdef in tdef.get("columns", []):
                if isinstance(cdef, str):
                    cols.append(ColumnSpec(name=cdef))
                else:
                    cols.append(
                        ColumnSpec(
                            name=cdef["name"],
                            dtype=cdef.get("type", "INT"),
                            nullable=cdef.get("nullable", True),
                        )
                    )
            unique_keys = tuple(tuple(uk) for uk in tdef.get("unique", []))
            pk = tuple(tdef.get("primary_key", ()))
            fks = tuple(
                ForeignKeySpec(
                    columns=tuple(fk["columns"]),
                    ref_table=fk["ref_table"],
                    ref_columns=tuple(fk["ref_columns"]),
                )
                for fk in tdef.get("foreign_keys", [])
            )
            tables[tname] = TableSpec(
                name=tname,
                columns=tuple(cols),
                unique_keys=unique_keys,
                primary_key=pk,
                foreign_keys=fks,
            )
        return cls(tables=tables)

    @classmethod
    def from_json_file(cls, path: str | Path) -> Schema:
        return cls.from_dict(json.loads(Path(path).read_text()))


_REF_IN_YML_RE = re.compile(r"ref\s*\(\s*(?:['\"][^'\"]+['\"]\s*,\s*)?['\"]([^'\"]+)['\"]\s*\)")
_INLINE_LIST_RE = re.compile(r"\[([^\]]+)\]")


def parse_dbt_schema_yml_text(text: str) -> dict[str, DbtModelConstraints]:
    """Parse dbt schema.yml text (no PyYAML required) for unique/not_null/relationships tests.

    Supports both dbt classic (`tests:`) and dbt >=1.8 (`data_tests:`) syntax,
    column-level `unique`, `not_null`, `relationships`, and model-level
    `dbt_utils.unique_combination_of_columns`.
    """
    not_null: dict[str, set[str]] = {}
    uniques: dict[str, list[tuple[str, ...]]] = {}
    fks: dict[str, list[ForeignKeySpec]] = {}

    def ensure(m: str) -> None:
        not_null.setdefault(m, set())
        uniques.setdefault(m, [])
        fks.setdefault(m, [])

    lines = text.splitlines()
    in_models = False
    model_indent: int | None = None
    col_list_indent: int | None = None
    cur_model: str | None = None
    cur_col: str | None = None
    in_combo_list = False
    combo_indent: int | None = None
    combo_cols: list[str] = []
    in_rel = False
    rel_indent: int | None = None
    rel_to: str | None = None
    rel_field: str | None = None

    def flush_combo() -> None:
        nonlocal in_combo_list, combo_indent, combo_cols
        if in_combo_list and cur_model and combo_cols:
            t = tuple(combo_cols)
            if t not in uniques[cur_model]:
                uniques[cur_model].append(t)
        in_combo_list = False
        combo_indent = None
        combo_cols = []

    def flush_rel() -> None:
        nonlocal in_rel, rel_indent, rel_to, rel_field
        if in_rel and cur_model and cur_col and rel_to and rel_field:
            fk = ForeignKeySpec(columns=(cur_col,), ref_table=rel_to, ref_columns=(rel_field,))
            if fk not in fks[cur_model]:
                fks[cur_model].append(fk)
        in_rel = False
        rel_indent = None
        rel_to = None
        rel_field = None

    for raw_line in lines:
        # Strip YAML comments outside quotes (simple heuristic)
        line = re.sub(r"\s+#.*$", "", raw_line)
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(stripped)

        if indent == 0 and not stripped.startswith("-"):
            flush_combo()
            flush_rel()
            in_models = stripped.startswith("models:")
            model_indent = None
            col_list_indent = None
            cur_model = None
            cur_col = None
            continue

        if not in_models:
            continue

        if in_combo_list and combo_indent is not None and indent <= combo_indent and not stripped.startswith("- "):
            flush_combo()
        if in_rel and rel_indent is not None and indent <= rel_indent:
            flush_rel()

        # Detect model entry vs column entry
        m_name = re.match(r"^-\s+name\s*:\s*['\"]?([a-zA-Z0-9_]+)['\"]?\s*$", stripped)
        if m_name:
            if model_indent is None or indent <= model_indent:
                flush_combo()
                flush_rel()
                model_indent = indent
                cur_model = m_name.group(1)
                cur_col = None
                col_list_indent = None
                ensure(cur_model)
                continue
            if col_list_indent is None or indent <= col_list_indent:
                flush_combo()
                flush_rel()
                col_list_indent = indent
                cur_col = m_name.group(1)
                continue

        if cur_model is None:
            continue

        # Exiting columns section back to model properties
        if col_list_indent is not None and indent < col_list_indent and not stripped.startswith("-"):
            flush_rel()
            cur_col = None
            col_list_indent = None

        if in_combo_list:
            m_item = re.match(r"^-\s+['\"]?([a-zA-Z0-9_]+)['\"]?\s*$", stripped)
            if m_item:
                combo_cols.append(m_item.group(1))
                continue
            flush_combo()

        if in_rel:
            m_to = re.match(r"^to\s*:\s*(.+)$", stripped)
            if m_to:
                m_ref = _REF_IN_YML_RE.search(m_to.group(1))
                if m_ref:
                    rel_to = m_ref.group(1)
                continue
            m_field = re.match(r"^field\s*:\s*['\"]?([a-zA-Z0-9_]+)['\"]?\s*$", stripped)
            if m_field:
                rel_field = m_field.group(1)
                continue

        # Model-level unique_combination_of_columns
        if "combination_of_columns" in stripped:
            m_inline = _INLINE_LIST_RE.search(stripped)
            if m_inline:
                cols = [c.strip().strip("'\"") for c in m_inline.group(1).split(",") if c.strip()]
                if cols:
                    t = tuple(cols)
                    if t not in uniques[cur_model]:
                        uniques[cur_model].append(t)
            else:
                in_combo_list = True
                combo_indent = indent
                combo_cols = []
            continue

        # Column-level tests
        if cur_col is not None:
            if re.match(r"^-\s+not_null\s*$", stripped) or re.match(r"^-\s+not_null\s*:", stripped):
                not_null[cur_model].add(cur_col)
                continue
            if re.match(r"^-\s+unique\s*$", stripped) or re.match(r"^-\s+unique\s*:", stripped):
                t = (cur_col,)
                if t not in uniques[cur_model]:
                    uniques[cur_model].append(t)
                continue
            if re.match(r"^-\s+relationships\s*:", stripped):
                flush_rel()
                in_rel = True
                rel_indent = indent
                rel_to = None
                rel_field = None
                continue

    flush_combo()
    flush_rel()

    return {
        m: DbtModelConstraints(
            model_name=m,
            not_null_columns=tuple(sorted(not_null[m])),
            unique_keys=tuple(uniques[m]),
            foreign_keys=tuple(fks[m]),
        )
        for m in sorted(not_null.keys())
        if not_null[m] or uniques[m] or fks[m]
    }


def load_dbt_schema_constraints(path: str | Path) -> dict[str, DbtModelConstraints]:
    """Load dbt schema.yml constraints from a file or recursively from a dbt repository."""
    p = Path(path)
    files = [p] if p.is_file() else sorted(list(p.rglob("*.yml")) + list(p.rglob("*.yaml")))
    merged_nn: dict[str, set[str]] = {}
    merged_uk: dict[str, list[tuple[str, ...]]] = {}
    merged_fk: dict[str, list[ForeignKeySpec]] = {}

    for f in files:
        if p.is_dir():
            parts = [x.lower() for x in f.relative_to(p).parts]
            if any(x in parts for x in ("tests", "integration_tests", "integration_test_project", ".github")):
                continue
        parsed = parse_dbt_schema_yml_text(f.read_text(errors="replace"))
        for m, dc in parsed.items():
            merged_nn.setdefault(m, set()).update(dc.not_null_columns)
            merged_uk.setdefault(m, [])
            for uk in dc.unique_keys:
                if uk not in merged_uk[m]:
                    merged_uk[m].append(uk)
            merged_fk.setdefault(m, [])
            for fk in dc.foreign_keys:
                if fk not in merged_fk[m]:
                    merged_fk[m].append(fk)

    return {
        m: DbtModelConstraints(
            model_name=m,
            not_null_columns=tuple(sorted(merged_nn[m])),
            unique_keys=tuple(merged_uk[m]),
            foreign_keys=tuple(merged_fk[m]),
        )
        for m in sorted(merged_nn.keys())
    }


def _parse_table_col_spec(spec: str) -> tuple[str, tuple[str, ...]]:
    """Parse `table.col` or composite `table:col1,col2` into (table_name, (col, ...))."""
    s = spec.strip()
    if ":" in s:
        tbl, cols_raw = s.split(":", 1)
        cols = tuple(c.strip() for c in cols_raw.split(",") if c.strip())
        if tbl.strip() and cols:
            return tbl.strip(), cols
    if "." in s:
        tbl, col = s.rsplit(".", 1)
        if tbl.strip() and col.strip():
            return tbl.strip(), (col.strip(),)
    raise ValueError(f"Expected 'table.col' or 'table:col1,col2', got '{spec}'")


def _parse_fk_spec(spec: str) -> tuple[str, ForeignKeySpec]:
    """Parse `child.col=parent.col` into (child_table, ForeignKeySpec)."""
    if "=" not in spec:
        raise ValueError(f"Expected 'child.col=parent.col', got '{spec}'")
    lhs, rhs = spec.split("=", 1)
    child_tbl, child_cols = _parse_table_col_spec(lhs)
    parent_tbl, parent_cols = _parse_table_col_spec(rhs)
    if len(child_cols) != len(parent_cols):
        raise ValueError(f"FK column count mismatch in '{spec}'")
    return child_tbl, ForeignKeySpec(columns=child_cols, ref_table=parent_tbl, ref_columns=parent_cols)


def infer_conservative_schema(
    sql: str,
    *,
    dialect: str = "duckdb",
    primary_keys: tuple[str, ...] = (),
    unique_keys: tuple[str, ...] = (),
    not_nulls: tuple[str, ...] = (),
    foreign_keys: tuple[str, ...] = (),
) -> Schema:
    """Infer a sound, maximally conservative Schema directly from a SQL query.

    All inferred columns default to `nullable=True` with NO unique/PK/FK constraints unless
    explicitly declared via `primary_keys`, `unique_keys`, `not_nulls`, or `foreign_keys`.
    This guarantees fail-closed soundness for zero-config `sqlprove check`.
    """
    import sqlglot
    from sqlglot import exp

    ast = sqlglot.parse_one(sql, read=dialect)
    cte_names = {c.alias.lower() for c in ast.find_all(exp.CTE) if c.alias}

    # Collect base tables and alias -> base table name mappings
    base_tables: dict[str, str] = {}  # lower -> original case
    alias_to_table: dict[str, str] = {}
    for tbl in ast.find_all(exp.Table):
        if not tbl.name:
            continue
        t_low = tbl.name.lower()
        if not tbl.catalog and not tbl.db and t_low in cte_names:
            continue
        base_tables.setdefault(t_low, tbl.name)
        alias_to_table[t_low] = t_low
        if tbl.alias:
            alias_to_table[tbl.alias.lower()] = t_low

    # Infer conservative column type hints from SQL expressions
    type_hints: dict[str, str] = {}
    for co in ast.find_all(exp.Coalesce):
        if isinstance(co.this, exp.Column) and co.expressions:
            d0 = co.expressions[0]
            if isinstance(d0, exp.Boolean):
                type_hints[co.this.name.lower()] = "BOOL"
            elif isinstance(d0, exp.Literal) and d0.is_string:
                type_hints[co.this.name.lower()] = "STRING"
    for eq in ast.find_all((exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE)):
        for side_a, side_b in ((eq.this, eq.expression), (eq.expression, eq.this)):
            if isinstance(side_a, exp.Column):
                cn = side_a.name.lower()
                if isinstance(side_b, exp.Boolean):
                    type_hints[cn] = "BOOL"
                elif isinstance(side_b, exp.Literal) and side_b.is_string:
                    type_hints.setdefault(cn, "STRING")
                elif isinstance(side_b, exp.Cast) and isinstance(side_b.to, exp.DataType):
                    dt_u = side_b.to.sql().upper()
                    if "TIMESTAMP" in dt_u or "DATETIME" in dt_u:
                        type_hints[cn] = "TIMESTAMP"
                    elif dt_u == "DATE":
                        type_hints[cn] = "DATE"
    for fn in ast.find_all((exp.Extract, exp.TimestampTrunc, exp.DateTrunc, exp.TimeToStr)):
        for c in fn.find_all(exp.Column):
            type_hints[c.name.lower()] = "TIMESTAMP"

    # Assign columns to tables (qualified columns go to their target table; unqualified to all base tables)
    table_cols: dict[str, dict[str, str]] = {t: {} for t in base_tables}  # t_low -> {col_low: orig_col}
    unqualified_cols: dict[str, str] = {}
    for col in ast.find_all(exp.Column):
        if not col.name or isinstance(col.this, exp.Star):
            continue
        c_low = col.name.lower()
        if col.table:
            t_low = alias_to_table.get(col.table.lower())
            if t_low and t_low in table_cols:
                table_cols[t_low].setdefault(c_low, col.name)
                continue
        unqualified_cols.setdefault(c_low, col.name)

    for t_low in table_cols:
        for c_low, cname in unqualified_cols.items():
            table_cols[t_low].setdefault(c_low, cname)

    # Parse explicit user-supplied constraints
    pk_map: dict[str, tuple[str, ...]] = {}
    uk_map: dict[str, list[tuple[str, ...]]] = {}
    nn_map: dict[str, set[str]] = {}
    fk_map: dict[str, list[ForeignKeySpec]] = {}

    for spec in primary_keys:
        tname, cols = _parse_table_col_spec(spec)
        tl = tname.lower()
        base_tables.setdefault(tl, tname)
        table_cols.setdefault(tl, {})
        for c in cols:
            table_cols[tl].setdefault(c.lower(), c)
        pk_map[tl] = cols
        nn_map.setdefault(tl, set()).update(c.lower() for c in cols)

    for spec in unique_keys:
        tname, cols = _parse_table_col_spec(spec)
        tl = tname.lower()
        base_tables.setdefault(tl, tname)
        table_cols.setdefault(tl, {})
        for c in cols:
            table_cols[tl].setdefault(c.lower(), c)
        uk_map.setdefault(tl, []).append(cols)

    for spec in not_nulls:
        tname, cols = _parse_table_col_spec(spec)
        tl = tname.lower()
        base_tables.setdefault(tl, tname)
        table_cols.setdefault(tl, {})
        for c in cols:
            table_cols[tl].setdefault(c.lower(), c)
        nn_map.setdefault(tl, set()).update(c.lower() for c in cols)

    for spec in foreign_keys:
        child_tbl, fk = _parse_fk_spec(spec)
        cl = child_tbl.lower()
        pl = fk.ref_table.lower()
        base_tables.setdefault(cl, child_tbl)
        base_tables.setdefault(pl, fk.ref_table)
        table_cols.setdefault(cl, {})
        table_cols.setdefault(pl, {})
        for c in fk.columns:
            table_cols[cl].setdefault(c.lower(), c)
        for c in fk.ref_columns:
            table_cols[pl].setdefault(c.lower(), c)
        fk_map.setdefault(cl, []).append(
            ForeignKeySpec(columns=fk.columns, ref_table=base_tables[pl], ref_columns=fk.ref_columns)
        )

    tables: dict[str, TableSpec] = {}
    for tl, orig_tname in base_tables.items():
        cols_dict = table_cols.get(tl, {})
        if not cols_dict:
            cols_dict = {"_col": "_col"}
        nn_set = nn_map.get(tl, set())
        col_specs = tuple(
            ColumnSpec(
                name=cname,
                dtype=type_hints.get(clow, "INT"),
                nullable=(clow not in nn_set),
            )
            for clow, cname in sorted(cols_dict.items())
        )
        tables[orig_tname] = TableSpec(
            name=orig_tname,
            columns=col_specs,
            unique_keys=tuple(uk_map.get(tl, ())),
            primary_key=pk_map.get(tl, ()),
            foreign_keys=tuple(fk_map.get(tl, ())),
        )
    return Schema(tables=tables)
