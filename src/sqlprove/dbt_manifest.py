"""dbt compile (`target/manifest.json`) ingestion, constraint extraction, and sound cross-model view unfolding."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from typing import Any

import sqlglot
from sqlglot import exp

from sqlprove.schema import (
    ColumnSpec,
    DbtModelConstraints,
    ForeignKeySpec,
    Schema,
    TableSpec,
    _REF_IN_YML_RE,
    normalize_dtype,
)

_VOLATILE_FUNCS = frozenset(
    {
        "rand",
        "random",
        "uuid",
        "uuid_string",
        "generate_uuid",
        "current_timestamp",
        "current_date",
        "current_time",
        "now",
        "getdate",
        "sysdate",
    }
)


def _norm_ident(s: str) -> str:
    return s.strip().strip('"`[]').lower()


def _norm_relation_name(rel: str | None) -> str | None:
    if not rel:
        return None
    parts = [_norm_ident(p) for p in rel.split(".") if p.strip()]
    return ".".join(parts) if parts else None


def _table_ref_key(tbl: exp.Table) -> tuple[str | None, str]:
    """Return (qualified_key_or_none, unqualified_name_lower) for a sqlglot Table node."""
    parts = [_norm_ident(p) for p in (tbl.catalog, tbl.db, tbl.name) if p]
    qual = ".".join(parts) if len(parts) > 1 else None
    return qual, _norm_ident(tbl.name)


def _has_volatile_func(ast: exp.Expression) -> bool:
    for fn in ast.find_all(exp.Func):
        fname = type(fn).__name__.lower()
        sql_head = fn.sql().split("(")[0].strip().lower()
        if fname in ("rand", "random", "currenttimestamp", "currentdate", "currenttime", "uuid"):
            return True
        if sql_head in _VOLATILE_FUNCS:
            return True
    return False


@dataclass(frozen=True)
class DbtManifestModel:
    unique_id: str
    name: str
    alias: str
    resource_type: str  # "model" | "seed" | "source"
    materialized: str  # "view" | "ephemeral" | "table" | "incremental" | "source" | "seed"
    relation_name: str | None
    original_file_path: str
    compiled_sql: str | None
    raw_sql: str | None
    depends_on: tuple[str, ...] = ()
    columns: dict[str, str] = field(default_factory=dict)  # col_name -> canonical dtype
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DbtManifest:
    models: dict[str, DbtManifestModel]  # unique_id -> model
    relations: dict[str, DbtManifestModel]  # unique_id -> model/seed/source
    constraints: dict[str, DbtModelConstraints]  # model_name_lower -> constraints
    adapter_type: str | None = None

    def find_relation_for_table(self, tbl: exp.Table) -> DbtManifestModel | None:
        """Resolve an AST Table reference to a manifest node (exact relation_name first, then alias/name)."""
        qual, unqual = _table_ref_key(tbl)
        if qual:
            for rel in self.relations.values():
                rn = _norm_relation_name(rel.relation_name)
                if rn and (rn == qual or rn.endswith("." + qual)):
                    return rel
        matches = [
            rel
            for rel in self.relations.values()
            if rel.alias.lower() == unqual or rel.name.lower() == unqual
        ]
        if len(matches) == 1:
            return matches[0]
        return None


def _extract_model_constraints(
    manifest_raw: dict[str, Any],
    id_to_model: dict[str, DbtManifestModel],
) -> dict[str, DbtModelConstraints]:
    """Extract unconditional NOT NULL, UNIQUE, PK, and FK constraints from dbt tests & model contracts.

    Fail-closed soundness rules:
    - Skip any test with a `config.where` filter (partial test does NOT hold table-wide).
    - Skip any test with `config.severity == 'warn'` (non-enforced warning).
    """
    not_null: dict[str, set[str]] = {}
    uniques: dict[str, list[tuple[str, ...]]] = {}
    fks: dict[str, list[ForeignKeySpec]] = {}

    def ensure(m_lower: str) -> None:
        not_null.setdefault(m_lower, set())
        uniques.setdefault(m_lower, [])
        fks.setdefault(m_lower, [])

    # 1. Model-level & column-level dbt contracts (`constraints:` in dbt >=1.5)
    for node in manifest_raw.get("nodes", {}).values():
        if node.get("resource_type") != "model":
            continue
        m_name = str(node.get("name", "")).lower()
        m_alias = str(node.get("alias") or m_name).lower()
        for key in {m_name, m_alias}:
            if key:
                ensure(key)

        for cname, cinfo in (node.get("columns") or {}).items():
            for con in cinfo.get("constraints") or []:
                ctype = str(con.get("type", "")).lower()
                if ctype == "not_null":
                    for key in {m_name, m_alias}:
                        not_null[key].add(cname)
                elif ctype in ("unique", "primary_key"):
                    for key in {m_name, m_alias}:
                        if (cname,) not in uniques[key]:
                            uniques[key].append((cname,))
                        if ctype == "primary_key":
                            not_null[key].add(cname)

        for con in node.get("constraints") or []:
            ctype = str(con.get("type", "")).lower()
            cols = tuple(str(c) for c in (con.get("columns") or []) if c)
            if not cols:
                continue
            if ctype in ("unique", "primary_key"):
                for key in {m_name, m_alias}:
                    if cols not in uniques[key]:
                        uniques[key].append(cols)
                    if ctype == "primary_key":
                        not_null[key].update(cols)

    # 2. Generic test nodes (`resource_type == 'test'`)
    for node in manifest_raw.get("nodes", {}).values():
        if node.get("resource_type") != "test":
            continue
        cfg = node.get("config") or {}
        if cfg.get("where"):
            continue
        if str(cfg.get("severity", "error")).strip().lower() == "warn":
            continue

        meta = node.get("test_metadata") or {}
        tname = str(meta.get("name", "")).strip().lower()
        kwargs = meta.get("kwargs") or {}

        deps = list((node.get("depends_on") or {}).get("nodes") or [])
        attached = node.get("attached_node")
        if not attached and deps:
            attached = deps[0]
        if not attached or attached not in id_to_model:
            continue

        target_model = id_to_model[attached]
        keys = {target_model.name.lower(), target_model.alias.lower()}
        for k in keys:
            ensure(k)

        col_name = node.get("column_name") or kwargs.get("column_name")
        if isinstance(col_name, str):
            col_name = col_name.strip().strip('"`')

        if tname == "not_null" and col_name:
            for k in keys:
                not_null[k].add(col_name)
        elif tname == "unique" and col_name:
            for k in keys:
                if (col_name,) not in uniques[k]:
                    uniques[k].append((col_name,))
        elif tname == "unique_combination_of_columns":
            combo = kwargs.get("combination_of_columns") or []
            cols = tuple(str(c).strip().strip('"`') for c in combo if str(c).strip())
            if cols:
                for k in keys:
                    if cols not in uniques[k]:
                        uniques[k].append(cols)
        elif tname == "relationships" and col_name:
            field_name = kwargs.get("field")
            if not isinstance(field_name, str) or not field_name.strip():
                continue
            field_name = field_name.strip().strip('"`')

            ref_model_name: str | None = None
            # Prefer depends_on second model/source node if present
            other_deps = [d for d in deps if d != attached and d in id_to_model]
            if len(other_deps) == 1:
                ref_model_name = id_to_model[other_deps[0]].alias
            else:
                to_val = str(kwargs.get("to") or "")
                m_ref = _REF_IN_YML_RE.search(to_val)
                if m_ref:
                    ref_model_name = m_ref.group(1)
            if ref_model_name:
                fk = ForeignKeySpec(
                    columns=(col_name,),
                    ref_table=ref_model_name,
                    ref_columns=(field_name,),
                )
                for k in keys:
                    if fk not in fks[k]:
                        fks[k].append(fk)

    out: dict[str, DbtModelConstraints] = {}
    for k in sorted(not_null.keys()):
        if not_null[k] or uniques[k] or fks[k]:
            out[k] = DbtModelConstraints(
                model_name=k,
                not_null_columns=tuple(sorted(not_null[k])),
                unique_keys=tuple(uniques[k]),
                foreign_keys=tuple(fks[k]),
            )
    return out


def load_dbt_manifest(path: str | Path) -> DbtManifest:
    """Load a dbt `target/manifest.json` file (supports dbt v1.3–v1.9+ / schema v8–v12)."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    adapter_type = (raw.get("metadata") or {}).get("adapter_type")

    models: dict[str, DbtManifestModel] = {}
    relations: dict[str, DbtManifestModel] = {}

    for uid, node in (raw.get("nodes") or {}).items():
        rtype = str(node.get("resource_type", "")).lower()
        if rtype not in ("model", "seed"):
            continue
        cfg = node.get("config") or {}
        mat = str(cfg.get("materialized") or ("seed" if rtype == "seed" else "view")).lower()
        name = str(node.get("name", ""))
        alias = str(node.get("alias") or name)
        cols: dict[str, str] = {}
        for cname, cinfo in (node.get("columns") or {}).items():
            dt_raw = cinfo.get("data_type")
            cols[cname] = normalize_dtype(dt_raw) if isinstance(dt_raw, str) and dt_raw.strip() else "INT"
        node_meta: dict[str, Any] = {}
        if isinstance(cfg.get("meta"), dict):
            node_meta.update(cfg["meta"])
        if isinstance(node.get("meta"), dict):
            node_meta.update(node["meta"])
        m = DbtManifestModel(
            unique_id=uid,
            name=name,
            alias=alias,
            resource_type=rtype,
            materialized=mat,
            relation_name=node.get("relation_name"),
            original_file_path=str(node.get("original_file_path") or ""),
            compiled_sql=node.get("compiled_code") or node.get("compiled_sql"),
            raw_sql=node.get("raw_code") or node.get("raw_sql"),
            depends_on=tuple((node.get("depends_on") or {}).get("nodes") or ()),
            columns=cols,
            meta=node_meta,
        )
        relations[uid] = m
        if rtype == "model":
            models[uid] = m

    for uid, src in (raw.get("sources") or {}).items():
        name = str(src.get("name", ""))
        ident = str(src.get("identifier") or name)
        cols = {}
        for cname, cinfo in (src.get("columns") or {}).items():
            dt_raw = cinfo.get("data_type")
            cols[cname] = normalize_dtype(dt_raw) if isinstance(dt_raw, str) and dt_raw.strip() else "INT"
        relations[uid] = DbtManifestModel(
            unique_id=uid,
            name=name,
            alias=ident,
            resource_type="source",
            materialized="source",
            relation_name=src.get("relation_name"),
            original_file_path=str(src.get("original_file_path") or ""),
            compiled_sql=None,
            raw_sql=None,
            depends_on=(),
            columns=cols,
        )

    constraints = _extract_model_constraints(raw, relations)
    return DbtManifest(
        models=models,
        relations=relations,
        constraints=constraints,
        adapter_type=adapter_type,
    )


@dataclass(frozen=True)
class UnfoldedQuery:
    sql: str
    unfolded_views: tuple[str, ...]
    skipped_views: tuple[str, ...]


def unfold_upstream_views(
    model: DbtManifestModel,
    manifest: DbtManifest,
    *,
    dialect: str = "bigquery",
    max_depth: int = 2,
) -> UnfoldedQuery:
    """Soundly inline upstream `view`/`ephemeral` dbt models as leading CTEs.

    Soundness invariants (fail-closed):
    - NEVER unfolds `table`, `incremental`, `materialized_view`, `seed`, or `source` models.
    - NEVER unfolds a view containing volatile/non-deterministic functions (e.g., CURRENT_TIMESTAMP, RANDOM).
    - NEVER unfolds recursive or cyclic view chains.
    - Renames hoisted inner CTEs on collision so outer scope bindings cannot be shadowed.
    """
    if not model.compiled_sql:
        return UnfoldedQuery(sql="", unfolded_views=(), skipped_views=())

    root_ast = sqlglot.parse_one(model.compiled_sql, read=dialect)
    if not isinstance(root_ast, (exp.Select, exp.Union)):
        return UnfoldedQuery(sql=model.compiled_sql, unfolded_views=(), skipped_views=())

    existing_ctes: list[exp.CTE] = list(root_ast.args["with_"].expressions) if root_ast.args.get("with_") else []
    used_names: set[str] = {c.alias.lower() for c in existing_ctes if c.alias}
    unfolded_views: list[str] = []
    skipped_views: list[str] = []
    hoisted_ctes: list[exp.CTE] = []
    # Map view unique_id -> allocated CTE alias
    inlined_map: dict[str, str] = {}

    def _alloc_name(preferred: str) -> str:
        base = re.sub(r"[^a-zA-Z0-9_]", "_", preferred).lower() or "v"
        cand = base
        idx = 1
        while cand in used_names:
            cand = f"__sqlprove_{base}_{idx}"
            idx += 1
        used_names.add(cand)
        return cand

    def _rewrite_table_refs(node: exp.Expression, rename_map: dict[str, str]) -> None:
        for t in list(node.find_all(exp.Table)):
            if not t.catalog and not t.db and t.name and t.name.lower() in rename_map:
                t.set("this", exp.to_identifier(rename_map[t.name.lower()]))

    def _inline_in_ast(target_ast: exp.Expression, active_stack: set[str], depth: int) -> None:
        if depth > max_depth:
            return
        # Snapshot table refs before mutation
        tables = list(target_ast.find_all(exp.Table))
        for tbl in tables:
            # Skip already-bound local CTE names
            if not tbl.catalog and not tbl.db and tbl.name and tbl.name.lower() in used_names:
                continue
            rel = manifest.find_relation_for_table(tbl)
            if rel is None or rel.resource_type != "model":
                continue
            # Only unfold logical views / ephemeral models (NEVER materialized tables!)
            if rel.materialized not in ("view", "ephemeral"):
                continue
            if rel.unique_id in active_stack:
                if rel.name not in skipped_views:
                    skipped_views.append(rel.name)
                continue
            if rel.unique_id in inlined_map:
                cte_name = inlined_map[rel.unique_id]
                tbl.set("catalog", None)
                tbl.set("db", None)
                tbl.set("this", exp.to_identifier(cte_name))
                continue
            if not rel.compiled_sql:
                if rel.name not in skipped_views:
                    skipped_views.append(rel.name)
                continue
            try:
                view_ast = sqlglot.parse_one(rel.compiled_sql, read=dialect)
            except Exception:
                if rel.name not in skipped_views:
                    skipped_views.append(rel.name)
                continue
            if not isinstance(view_ast, (exp.Select, exp.Union)) or _has_volatile_func(view_ast):
                if rel.name not in skipped_views:
                    skipped_views.append(rel.name)
                continue

            # Recursively unfold views referenced inside this view first (topological order!)
            _inline_in_ast(view_ast, active_stack | {rel.unique_id}, depth + 1)

            # Hoist any inner CTEs from the view cleanly with collision-free aliases
            inner_rename: dict[str, str] = {}
            if view_ast.args.get("with_"):
                for inner_cte in list(view_ast.args["with_"].expressions):
                    old_alias = inner_cte.alias.lower()
                    new_alias = _alloc_name(old_alias)
                    inner_body = inner_cte.this.copy()
                    _rewrite_table_refs(inner_body, inner_rename)
                    hoisted_ctes.append(
                        exp.CTE(this=inner_body, alias=exp.TableAlias(this=exp.to_identifier(new_alias)))
                    )
                    inner_rename[old_alias] = new_alias
                view_ast.set("with_", None)

            _rewrite_table_refs(view_ast, inner_rename)
            view_cte_name = _alloc_name(rel.alias or rel.name)
            hoisted_ctes.append(
                exp.CTE(this=view_ast, alias=exp.TableAlias(this=exp.to_identifier(view_cte_name)))
            )
            inlined_map[rel.unique_id] = view_cte_name
            unfolded_views.append(rel.name)

            # Point the consuming table reference to the new CTE (preserving alias!)
            tbl.set("catalog", None)
            tbl.set("db", None)
            tbl.set("this", exp.to_identifier(view_cte_name))

    _inline_in_ast(root_ast, {model.unique_id}, 1)

    if hoisted_ctes:
        combined_ctes = [*hoisted_ctes, *existing_ctes]
        root_ast.set("with_", exp.With(expressions=combined_ctes))

    return UnfoldedQuery(
        sql=root_ast.sql(dialect=dialect),
        unfolded_views=tuple(unfolded_views),
        skipped_views=tuple(skipped_views),
    )


def _infer_col_types_from_ast(ast: exp.Expression) -> dict[str, str]:
    """Conservative AST-based column type hints for columns lacking explicit manifest data_type."""
    hints: dict[str, str] = {}
    for co in ast.find_all(exp.Coalesce):
        if isinstance(co.this, exp.Column) and co.expressions:
            d0 = co.expressions[0]
            if isinstance(d0, exp.Boolean):
                hints[co.this.name.lower()] = "BOOL"
            elif isinstance(d0, exp.Literal) and d0.is_string:
                hints[co.this.name.lower()] = "STRING"
    for eq in ast.find_all((exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE)):
        for side_a, side_b in ((eq.this, eq.expression), (eq.expression, eq.this)):
            if isinstance(side_a, exp.Column):
                cn = side_a.name.lower()
                if isinstance(side_b, exp.Boolean):
                    hints[cn] = "BOOL"
                elif isinstance(side_b, exp.Literal) and side_b.is_string:
                    hints.setdefault(cn, "STRING")
                elif isinstance(side_b, exp.Cast) and isinstance(side_b.to, exp.DataType):
                    dt_u = side_b.to.sql().upper()
                    if "TIMESTAMP" in dt_u or "DATETIME" in dt_u:
                        hints[cn] = "TIMESTAMP"
                    elif dt_u == "DATE":
                        hints[cn] = "DATE"
    for fn in ast.find_all((exp.Extract, exp.TimestampTrunc, exp.DateTrunc, exp.TimeToStr)):
        for c in fn.find_all(exp.Column):
            hints[c.name.lower()] = "TIMESTAMP"
    return hints


def build_schema_for_query(
    sql: str,
    manifest: DbtManifest,
    *,
    dialect: str = "bigquery",
    extra_dbt_constraints: dict[str, DbtModelConstraints] | None = None,
) -> Schema | None:
    """Build a sound conservative Schema for a compiled (or unfolded) dbt SQL query.

    Returns None (fail closed) if two distinct qualified relations in the same query
    collide on the same unqualified table name.
    """
    ast = sqlglot.parse_one(sql, read=dialect)
    cte_names: set[str] = set()
    for cte in ast.find_all(exp.CTE):
        if cte.alias:
            cte_names.add(cte.alias.lower())

    # Detect unqualified name collisions across distinct qualified base tables
    seen_base: dict[str, tuple[str | None, DbtManifestModel | None]] = {}
    for tbl in ast.find_all(exp.Table):
        if not tbl.name:
            continue
        qual, unqual = _table_ref_key(tbl)
        if not qual and unqual in cte_names:
            continue
        rel = manifest.find_relation_for_table(tbl)
        if unqual in seen_base:
            prev_qual, prev_rel = seen_base[unqual]
            if prev_qual and qual and prev_qual != qual:
                return None
            if prev_rel and rel and prev_rel.unique_id != rel.unique_id:
                return None
        seen_base[unqual] = (qual, rel)

    if not seen_base:
        return Schema(tables={})

    # Collect referenced column names per table alias / unqualified pool
    type_hints = _infer_col_types_from_ast(ast)
    all_col_names = {c.name for c in ast.find_all(exp.Column) if c.name}

    # Merge manifest constraints + optional extra schema.yml constraints
    merged_constraints: dict[str, DbtModelConstraints] = dict(manifest.constraints)
    if extra_dbt_constraints:
        for k, dc in extra_dbt_constraints.items():
            kl = k.lower()
            if kl in merged_constraints:
                cur = merged_constraints[kl]
                nn = tuple(sorted(set(cur.not_null_columns) | set(dc.not_null_columns)))
                uks = list(cur.unique_keys)
                for uk in dc.unique_keys:
                    if uk not in uks:
                        uks.append(uk)
                fks = list(cur.foreign_keys)
                for fk in dc.foreign_keys:
                    if fk not in fks:
                        fks.append(fk)
                merged_constraints[kl] = DbtModelConstraints(kl, nn, tuple(uks), tuple(fks))
            else:
                merged_constraints[kl] = dc

    tables: dict[str, TableSpec] = {}
    for unqual, (_, rel) in seen_base.items():
        col_map: dict[str, ColumnSpec] = {}
        if rel is not None:
            for cname, dtype in rel.columns.items():
                col_map[cname.lower()] = ColumnSpec(cname, dtype, nullable=True)

        # Lookup constraints by relation alias, model name, or unqualified table name
        dc: DbtModelConstraints | None = None
        candidates = [unqual]
        if rel is not None:
            candidates = [rel.alias.lower(), rel.name.lower(), unqual]
        for ck in candidates:
            if ck in merged_constraints:
                dc = merged_constraints[ck]
                break

        if dc is not None:
            for cname in dc.not_null_columns:
                col_map.setdefault(cname.lower(), ColumnSpec(cname, type_hints.get(cname.lower(), "INT"), nullable=True))
            for uk in dc.unique_keys:
                for cname in uk:
                    col_map.setdefault(cname.lower(), ColumnSpec(cname, type_hints.get(cname.lower(), "INT"), nullable=True))
            for fk in dc.foreign_keys:
                for cname in fk.columns:
                    col_map.setdefault(cname.lower(), ColumnSpec(cname, type_hints.get(cname.lower(), "INT"), nullable=True))

        for cname in sorted(all_col_names):
            col_map.setdefault(cname.lower(), ColumnSpec(cname, type_hints.get(cname.lower(), "INT"), nullable=True))

        tables[unqual] = TableSpec(name=unqual, columns=tuple(col_map.values()))

    base_schema = Schema(tables=tables)
    # Re-key constraints by unqualified table name present in `base_schema`
    rekeyed: dict[str, DbtModelConstraints] = {}
    for unqual, (_, rel) in seen_base.items():
        candidates = [rel.alias.lower(), rel.name.lower(), unqual] if rel is not None else [unqual]
        for ck in candidates:
            if ck in merged_constraints:
                rekeyed[unqual] = merged_constraints[ck]
                break

    return base_schema.with_dbt_constraints(rekeyed)
