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
