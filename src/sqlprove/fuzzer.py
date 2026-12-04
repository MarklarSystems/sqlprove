"""DuckDB concrete counterexample confirmation and randomized differential fuzzing."""

from __future__ import annotations

from collections import Counter
import datetime as dt
import random
from typing import Any

import duckdb
import sqlglot

from sqlprove.schema import ColumnSpec, Schema, TableSpec

_EPOCH_DATE = dt.date(1970, 1, 1)
_EPOCH_DT = dt.datetime(1970, 1, 1, 0, 0, 0)


def _to_duckdb_sql(sql: str, dialect: str, schema: Schema | None = None) -> str:
    ast = sqlglot.parse_one(sql, read=dialect)
    if schema is not None:
        # Strip warehouse catalog/database qualifiers on base tables loaded locally in DuckDB
        for tbl in ast.find_all(sqlglot.exp.Table):
            if tbl.name and (tbl.catalog or tbl.db) and schema.has_table(tbl.name):
                tbl.set("catalog", None)
                tbl.set("db", None)
    duck_sql = ast.sql(dialect="duckdb")
    # Normalize Snowflake / BigQuery 2-row cross-join idioms for DuckDB execution
    duck_sql = duck_sql.replace(
        "CROSS JOIN (SELECT column1 AS _branch FROM (VALUES (0), (1))) AS _s",
        "CROSS JOIN (VALUES (0), (1)) AS _s(_branch)",
    )
    return duck_sql


def _duckdb_col_type(col: ColumnSpec) -> str:
    ct = col.canonical_dtype
    if ct == "BOOL":
        return "BOOLEAN"
    if ct == "STRING":
        return "VARCHAR"
    if ct == "DATE":
        return "DATE"
    if ct == "TIMESTAMP":
        return "TIMESTAMP"
    return "BIGINT"


def _coerce_value_for_duckdb(col: ColumnSpec, val: Any) -> Any:
    if val is None:
        return None
    ct = col.canonical_dtype
    if ct == "BOOL":
        return bool(val)
    if ct == "STRING":
        return str(val)
    if ct == "DATE":
        if isinstance(val, dt.date) and not isinstance(val, dt.datetime):
            return val
        if isinstance(val, int):
            return _EPOCH_DATE + dt.timedelta(days=val)
        return dt.date.fromisoformat(str(val))
    if ct == "TIMESTAMP":
        if isinstance(val, dt.datetime):
            return val
        if isinstance(val, int):
            return _EPOCH_DT + dt.timedelta(seconds=val)
        return dt.datetime.fromisoformat(str(val))
    return int(val)


def _load_tables(
    con: duckdb.DuckDBPyConnection,
    schema: Schema,
    tables_data: dict[str, list[dict[str, Any]]],
) -> None:
    for tname, tspec in schema.tables.items():
        col_defs = ", ".join(f'"{c.name}" {_duckdb_col_type(c)}' for c in tspec.columns)
        con.execute(f'CREATE TABLE "{tname}" ({col_defs})')
        rows = tables_data.get(tname, [])
        if rows:
            placeholders = ", ".join(["?"] * len(tspec.columns))
            col_list = ", ".join(f'"{c.name}"' for c in tspec.columns)
            tuples = [
                tuple(_coerce_value_for_duckdb(c, r.get(c.name)) for c in tspec.columns)
                for r in rows
            ]
            con.executemany(f'INSERT INTO "{tname}" ({col_list}) VALUES ({placeholders})', tuples)


def _normalize_cell(v: Any) -> Any:
    if v is None:
        return None
    if isinstance(v, bool):
        return bool(v)
    if isinstance(v, dt.datetime):
        return ("TS", v.isoformat())
    if isinstance(v, dt.date):
        return ("DATE", v.isoformat())
    return v


def _normalize_row(row: tuple[Any, ...]) -> tuple[Any, ...]:
    return tuple(_normalize_cell(v) for v in row)


def confirm_counterexample_in_duckdb(
    q1_sql: str,
    q2_sql: str,
    schema: Schema,
    tables_data: dict[str, list[dict[str, Any]]],
    *,
    dialect: str = "duckdb",
) -> tuple[bool, list[tuple[Any, ...]], list[tuple[Any, ...]]]:
    """Execute q1 and q2 on concrete tables in DuckDB; return (differs, rows1, rows2)."""
    con = duckdb.connect(":memory:")
    try:
        _load_tables(con, schema, tables_data)
        d1 = _to_duckdb_sql(q1_sql, dialect, schema)
        d2 = _to_duckdb_sql(q2_sql, dialect, schema)
        rows1 = [_normalize_row(r) for r in con.execute(d1).fetchall()]
        rows2 = [_normalize_row(r) for r in con.execute(d2).fetchall()]
        return Counter(rows1) != Counter(rows2), rows1, rows2
    finally:
        con.close()


def _topo_sort_tables(schema: Schema) -> list[str]:
    """Order tables so FK target tables are populated before referencing tables."""
    visited: set[str] = set()
    order: list[str] = []

    def dfs(name: str, stack: set[str]) -> None:
        if name in visited or name in stack:
            return
        stack.add(name)
        tspec = schema.tables[name]
        for fk in tspec.foreign_keys:
            if schema.has_table(fk.ref_table):
                ref_actual = schema.get_table(fk.ref_table).name
                if ref_actual != name:
                    dfs(ref_actual, stack)
        stack.remove(name)
        visited.add(name)
        order.append(name)

    for tname in schema.tables:
        dfs(tname, set())
    return order


def _random_value(col: ColumnSpec, rng: random.Random, extra_strings: list[str]) -> Any:
    ct = col.canonical_dtype
    if ct == "BOOL":
        return rng.choice([False, True])
    if ct == "STRING":
        pool = ["", "a", "b", "paid", "pending", "refunded", *extra_strings]
        return rng.choice(pool)
    if ct == "DATE":
        # Cluster around month/year/leap-day boundaries
        base_days = [
            (dt.date(2024, 2, 28) - _EPOCH_DATE).days,
            (dt.date(2024, 2, 29) - _EPOCH_DATE).days,
            (dt.date(2024, 3, 1) - _EPOCH_DATE).days,
            (dt.date(2025, 12, 19) - _EPOCH_DATE).days,
            (dt.date(2025, 12, 20) - _EPOCH_DATE).days,
            (dt.date(2025, 12, 31) - _EPOCH_DATE).days,
            (dt.date(2026, 1, 1) - _EPOCH_DATE).days,
        ]
        return rng.choice(base_days)
    if ct == "TIMESTAMP":
        # Cluster around exact midnight / 23:59:59 / 00:00:01 boundary timestamps!
        samples = [
            dt.datetime(2024, 2, 29, 23, 59, 59),
            dt.datetime(2024, 3, 1, 0, 0, 0),
            dt.datetime(2025, 11, 30, 23, 59, 59),
            dt.datetime(2025, 12, 1, 0, 0, 0),
            dt.datetime(2025, 12, 19, 23, 59, 59),
            dt.datetime(2025, 12, 20, 0, 0, 0),
            dt.datetime(2025, 12, 20, 0, 0, 1),
            dt.datetime(2025, 12, 20, 12, 30, 0),
            dt.datetime(2025, 12, 31, 23, 59, 59),
            dt.datetime(2026, 1, 1, 0, 0, 0),
        ]
        return int((rng.choice(samples) - _EPOCH_DT).total_seconds())
    return rng.choice([-1, 0, 1, 2, 5])


def _random_table(
    tspec: TableSpec,
    rng: random.Random,
    max_rows: int,
    populated: dict[str, list[dict[str, Any]]],
    schema: Schema,
    extra_strings: list[str],
) -> list[dict[str, Any]]:
    n = rng.randint(0, max_rows)
    rows: list[dict[str, Any]] = []
    unique_constraints = tspec.all_unique_constraints()

    attempts = 0
    while len(rows) < n and attempts < n * 15 + 15:
        attempts += 1
        rec: dict[str, Any] = {}
        for col in tspec.columns:
            if tspec.is_nullable(col.name) and rng.random() < 0.30:
                rec[col.name] = None
            else:
                rec[col.name] = _random_value(col, rng, extra_strings)

        # Enforce FOREIGN KEY constraints by sampling from already-populated parent rows
        fk_ok = True
        for fk in tspec.foreign_keys:
            if not schema.has_table(fk.ref_table):
                continue
            ref_name = schema.get_table(fk.ref_table).name
            ref_rows = populated.get(ref_name, [])
            # If any FK col is nullable and already None, MATCH SIMPLE allows it
            if any(rec[c] is None for c in fk.columns):
                continue
            valid_parent_tuples = [
                tuple(pr[rc] for rc in fk.ref_columns)
                for pr in ref_rows
                if all(pr[rc] is not None for rc in fk.ref_columns)
            ]
            if not valid_parent_tuples:
                # Can't satisfy non-null FK if parent table has no matching non-null row
                if all(tspec.is_nullable(c) for c in fk.columns):
                    for c in fk.columns:
                        rec[c] = None
                else:
                    fk_ok = False
                    break
            else:
                chosen = rng.choice(valid_parent_tuples)
                for c, v in zip(fk.columns, chosen):
                    rec[c] = v
        if not fk_ok:
            continue

        conflict = False
        for uk in unique_constraints:
            key = tuple(rec[c] for c in uk)
            if any(v is None for v in key):
                continue
            if any(tuple(prev[c] for c in uk) == key for prev in rows):
                conflict = True
                break
        if not conflict:
            rows.append(rec)
    return rows


def _extract_string_literals(sql: str, dialect: str) -> list[str]:
    try:
        ast = sqlglot.parse_one(sql, read=dialect)
        return sorted({str(lit.this) for lit in ast.find_all(sqlglot.exp.Literal) if lit.is_string})
    except Exception:
        return []


def differential_fuzz(
    q1_sql: str,
    q2_sql: str,
    schema: Schema,
    *,
    trials: int = 100,
    max_rows: int = 6,
    dialect: str = "duckdb",
    seed: int = 20261204,
) -> dict[str, Any] | None:
    """Run randomized NULL/duplicate/FK-aware DuckDB fuzzing.

    Returns None if all trials matched, or a dict with the first failing counterexample.
    """
    rng = random.Random(seed)
    extra_strings = sorted(
        set(_extract_string_literals(q1_sql, dialect)) | set(_extract_string_literals(q2_sql, dialect))
    )
    table_order = _topo_sort_tables(schema)
    d1 = _to_duckdb_sql(q1_sql, dialect, schema)
    d2 = _to_duckdb_sql(q2_sql, dialect, schema)

    con = duckdb.connect(":memory:")
    try:
        for tname, tspec in schema.tables.items():
            col_defs = ", ".join(f'"{c.name}" {_duckdb_col_type(c)}' for c in tspec.columns)
            con.execute(f'CREATE TABLE "{tname}" ({col_defs})')

        for trial in range(trials):
            data: dict[str, list[dict[str, Any]]] = {}
            for tname in table_order:
                tspec = schema.tables[tname]
                rows = _random_table(tspec, rng, max_rows, data, schema, extra_strings)
                data[tname] = rows
                con.execute(f'DELETE FROM "{tname}"')
                if rows:
                    placeholders = ", ".join(["?"] * len(tspec.columns))
                    col_list = ", ".join(f'"{c.name}"' for c in tspec.columns)
                    tuples = [
                        tuple(_coerce_value_for_duckdb(c, r.get(c.name)) for c in tspec.columns)
                        for r in rows
                    ]
                    con.executemany(f'INSERT INTO "{tname}" ({col_list}) VALUES ({placeholders})', tuples)

            r1 = [_normalize_row(r) for r in con.execute(d1).fetchall()]
            r2 = [_normalize_row(r) for r in con.execute(d2).fetchall()]
            if Counter(r1) != Counter(r2):
                return {"trial": trial, "tables": data, "q1_rows": r1, "q2_rows": r2}
        return None
    finally:
        con.close()
