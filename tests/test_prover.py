"""Unit & differential tests for the Z3 SQL equivalence prover, algebraic rules, and rewrite gate."""

from sqlprove.fuzzer import differential_fuzz
from sqlprove.prover import ProofStatus, prove_equivalence
from sqlprove.rewrites import only_verified, verify_rewrites
from sqlprove.schema import ColumnSpec, ForeignKeySpec, Schema, TableSpec


def _base_schema(*, customers_unique: bool = True, fk: bool = False, order_cid_nullable: bool = True) -> Schema:
    return Schema(
        tables={
            "orders": TableSpec(
                name="orders",
                columns=(
                    ColumnSpec("id", "INT", nullable=False),
                    ColumnSpec("customer_id", "INT", nullable=order_cid_nullable),
                    ColumnSpec("amount", "INT", nullable=True),
                    ColumnSpec("bonus", "INT", nullable=True),
                    ColumnSpec("status", "STRING", nullable=True),
                    ColumnSpec("is_deleted", "BOOL", nullable=True),
                    ColumnSpec("created_at", "TIMESTAMP", nullable=True),
                ),
                primary_key=("id",),
                foreign_keys=(ForeignKeySpec(("customer_id",), "customers", ("id",)),) if fk else (),
            ),
            "customers": TableSpec(
                name="customers",
                columns=(
                    ColumnSpec("id", "INT", nullable=not customers_unique),
                    ColumnSpec("tier", "INT", nullable=True),
                    ColumnSpec("value_type", "STRING", nullable=True),
                ),
                primary_key=("id",) if customers_unique else (),
            ),
            "blocked": TableSpec(
                name="blocked",
                columns=(ColumnSpec("customer_id", "INT", nullable=True),),
            ),
        }
    )


def test_dead_left_join_safe_with_unique_rhs() -> None:
    schema = _base_schema(customers_unique=True)
    q1 = "SELECT o.id, o.amount FROM orders o LEFT JOIN customers c ON o.customer_id = c.id"
    q2 = "SELECT o.id, o.amount FROM orders o"
    res = prove_equivalence(q1, q2, schema, bound=3)
    assert res.status == ProofStatus.ALGEBRAICALLY_PROVEN
    assert res.rule_name == "A1_dead_left_join_unique_rhs"
    res_z3 = prove_equivalence(q1, q2, schema, bound=3, use_algebraic=False)
    assert res_z3.status == ProofStatus.BOUNDED_VERIFIED
    assert differential_fuzz(q1, q2, schema, trials=150) is None


def test_dead_left_join_caught_without_unique_rhs() -> None:
    schema = _base_schema(customers_unique=False)
    q1 = "SELECT o.id, o.amount FROM orders o LEFT JOIN customers c ON o.customer_id = c.id"
    q2 = "SELECT o.id, o.amount FROM orders o"
    res = prove_equivalence(q1, q2, schema, bound=3)
    assert res.status == ProofStatus.COUNTEREXAMPLE_FOUND
    assert res.duckdb_confirmed is True


def test_dead_inner_join_requires_not_null_fk_and_unique_rhs() -> None:
    q1 = "SELECT o.id, o.amount FROM orders o INNER JOIN customers c ON o.customer_id = c.id"
    q2 = "SELECT o.id, o.amount FROM orders o"

    # Safe when FK + NOT NULL + UNIQUE RHS all hold
    s_safe = _base_schema(customers_unique=True, fk=True, order_cid_nullable=False)
    res_alg = prove_equivalence(q1, q2, s_safe, bound=3)
    assert res_alg.status == ProofStatus.ALGEBRAICALLY_PROVEN
    assert res_alg.rule_name == "A2_dead_inner_join_with_fk"
    res_z3 = prove_equivalence(q1, q2, s_safe, bound=3, use_algebraic=False)
    assert res_z3.status == ProofStatus.BOUNDED_VERIFIED
    assert differential_fuzz(q1, q2, s_safe, trials=150) is None

    # Bug caught when FK column is nullable (INNER JOIN drops NULL customer_id!)
    s_null_fk = _base_schema(customers_unique=True, fk=True, order_cid_nullable=True)
    res_null = prove_equivalence(q1, q2, s_null_fk, bound=2)
    assert res_null.status == ProofStatus.COUNTEREXAMPLE_FOUND
    assert res_null.duckdb_confirmed is True

    # Bug caught without FK (INNER JOIN drops unmatched customer_id!)
    s_no_fk = _base_schema(customers_unique=True, fk=False, order_cid_nullable=False)
    res_nofk = prove_equivalence(q1, q2, s_no_fk, bound=2)
    assert res_nofk.status == ProofStatus.COUNTEREXAMPLE_FOUND
    assert res_nofk.duckdb_confirmed is True


def test_left_join_on_to_where_bug_caught() -> None:
    schema = _base_schema(customers_unique=True)
    q1 = "SELECT o.id FROM orders o LEFT JOIN customers c ON o.customer_id = c.id AND c.tier = 1"
    q2 = "SELECT o.id FROM orders o LEFT JOIN customers c ON o.customer_id = c.id WHERE c.tier = 1"
    res = prove_equivalence(q1, q2, schema, bound=2)
    assert res.status == ProofStatus.COUNTEREXAMPLE_FOUND
    assert res.duckdb_confirmed is True


def test_not_in_to_not_exists_null_trap_caught() -> None:
    schema = _base_schema(customers_unique=True)
    q1 = "SELECT o.id FROM orders o WHERE o.customer_id NOT IN (SELECT b.customer_id FROM blocked b)"
    q2 = "SELECT o.id FROM orders o WHERE NOT EXISTS (SELECT 1 FROM blocked b WHERE b.customer_id = o.customer_id)"
    res = prove_equivalence(q1, q2, schema, bound=2)
    assert res.status == ProofStatus.COUNTEREXAMPLE_FOUND
    assert res.duckdb_confirmed is True


def test_three_valued_or_tautology_trap_caught() -> None:
    schema = _base_schema(customers_unique=True)
    q1 = "SELECT o.id FROM orders o WHERE o.amount = 1 OR o.amount <> 1"
    q2 = "SELECT o.id FROM orders o"
    res = prove_equivalence(q1, q2, schema, bound=2)
    assert res.status == ProofStatus.COUNTEREXAMPLE_FOUND
    assert res.duckdb_confirmed is True


def test_distinct_with_group_by_proven_safe_and_finer_groupby_caught() -> None:
    schema = _base_schema(customers_unique=True)
    q1 = "SELECT DISTINCT o.customer_id, COUNT(*) AS n FROM orders o GROUP BY o.customer_id"
    q2 = "SELECT o.customer_id, COUNT(*) AS n FROM orders o GROUP BY o.customer_id"
    res = prove_equivalence(q1, q2, schema, bound=3)
    assert res.status == ProofStatus.ALGEBRAICALLY_PROVEN
    assert differential_fuzz(q1, q2, schema, trials=150) is None

    # Trap: GROUP BY is finer than SELECT projection — dropping DISTINCT is WRONG!
    q3 = "SELECT DISTINCT o.customer_id FROM orders o GROUP BY o.customer_id, o.status"
    q4 = "SELECT o.customer_id FROM orders o GROUP BY o.customer_id, o.status"
    res_bad = prove_equivalence(q3, q4, schema, bound=3)
    assert res_bad.status == ProofStatus.COUNTEREXAMPLE_FOUND
    assert res_bad.duckdb_confirmed is True


def test_distinct_on_nullable_unique_key_trap_caught() -> None:
    # SQL UNIQUE permits multiple NULLs, so DISTINCT on a nullable UNIQUE key is NOT redundant!
    s = Schema(
        tables={
            "t": TableSpec(
                name="t",
                columns=(ColumnSpec("uk", "INT", nullable=True),),
                unique_keys=(("uk",),),
            )
        }
    )
    q1 = "SELECT DISTINCT uk FROM t"
    q2 = "SELECT uk FROM t"
    res = prove_equivalence(q1, q2, s, bound=2)
    assert res.status == ProofStatus.COUNTEREXAMPLE_FOUND
    assert res.duckdb_confirmed is True


def test_cte_predicate_pushdown_proven_safe() -> None:
    schema = _base_schema(customers_unique=True)
    q1 = (
        "WITH base AS (SELECT o.id, o.amount FROM orders o) "
        "SELECT id, amount FROM base WHERE amount > 10"
    )
    q2 = "SELECT o.id, o.amount FROM orders o WHERE o.amount > 10"
    res = prove_equivalence(q1, q2, schema, bound=3)
    assert res.status == ProofStatus.BOUNDED_VERIFIED
    assert differential_fuzz(q1, q2, schema, trials=100) is None


def test_count_star_vs_count_nullable_col_caught() -> None:
    schema = _base_schema(customers_unique=True)
    q1 = "SELECT o.customer_id, COUNT(*) AS n FROM orders o GROUP BY o.customer_id"
    q2 = "SELECT o.customer_id, COUNT(o.amount) AS n FROM orders o GROUP BY o.customer_id"
    res = prove_equivalence(q1, q2, schema, bound=2)
    assert res.status == ProofStatus.COUNTEREXAMPLE_FOUND
    assert res.duckdb_confirmed is True


def test_sum_add_null_trap_caught() -> None:
    schema = _base_schema(customers_unique=True)
    q1 = "SELECT o.customer_id, SUM(o.amount) + SUM(o.bonus) AS total FROM orders o GROUP BY o.customer_id"
    q2 = "SELECT o.customer_id, SUM(o.amount + o.bonus) AS total FROM orders o GROUP BY o.customer_id"
    res = prove_equivalence(q1, q2, schema, bound=2)
    assert res.status == ProofStatus.COUNTEREXAMPLE_FOUND
    assert res.duckdb_confirmed is True


def test_having_min_max_count_distinct() -> None:
    schema = _base_schema(customers_unique=True)
    # Valid HAVING + MIN/MAX
    q1 = "SELECT customer_id, MIN(amount) AS lo, MAX(amount) AS hi FROM orders GROUP BY 1 HAVING COUNT(*) > 1"
    q2 = "WITH g AS (SELECT customer_id, MIN(amount) AS lo, MAX(amount) AS hi, COUNT(*) AS c FROM orders GROUP BY customer_id) SELECT customer_id, lo, hi FROM g WHERE c > 1"
    res = prove_equivalence(q1, q2, schema, bound=3)
    assert res.status == ProofStatus.BOUNDED_VERIFIED
    assert differential_fuzz(q1, q2, schema, trials=100) is None

    # COUNT(DISTINCT amount) vs COUNT(amount) bug caught!
    q3 = "SELECT customer_id, COUNT(DISTINCT amount) AS n FROM orders GROUP BY customer_id"
    q4 = "SELECT customer_id, COUNT(amount) AS n FROM orders GROUP BY customer_id"
    res_cd = prove_equivalence(q3, q4, schema, bound=2)
    assert res_cd.status == ProofStatus.COUNTEREXAMPLE_FOUND
    assert res_cd.duckdb_confirmed is True


def test_multi_cte_filtered_agg_requires_not_null_key() -> None:
    q1 = (
        "WITH a AS (SELECT customer_id, SUM(amount) AS s1 FROM orders WHERE status = 'paid' GROUP BY customer_id), "
        "b AS (SELECT customer_id, SUM(amount) AS s2 FROM orders WHERE status = 'refunded' GROUP BY customer_id) "
        "SELECT a.customer_id, a.s1, b.s2 FROM a LEFT JOIN b ON a.customer_id = b.customer_id"
    )
    q2 = (
        "SELECT customer_id, "
        "SUM(CASE WHEN status = 'paid' THEN amount END) AS s1, "
        "SUM(CASE WHEN status = 'refunded' THEN amount END) AS s2 "
        "FROM orders WHERE status IN ('paid', 'refunded') "
        "GROUP BY customer_id HAVING COUNT(CASE WHEN status = 'paid' THEN 1 END) > 0"
    )
    # Caught when customer_id is nullable (NULL group key doesn't match NULL = NULL in LEFT JOIN!)
    s_null = _base_schema(order_cid_nullable=True)
    res_bad = prove_equivalence(q1, q2, s_null, bound=2)
    assert res_bad.status == ProofStatus.COUNTEREXAMPLE_FOUND
    assert res_bad.duckdb_confirmed is True

    # Proven when customer_id is NOT NULL!
    s_nn = _base_schema(order_cid_nullable=False)
    res_ok = prove_equivalence(q1, q2, s_nn, bound=2)
    assert res_ok.status == ProofStatus.BOUNDED_VERIFIED
    assert differential_fuzz(q1, q2, s_nn, trials=150) is None


def test_date_trunc_off_by_one_and_extract_range_proofs() -> None:
    schema = _base_schema()
    # Off-by-one bug caught by Z3 + DuckDB (synthesizes 2025-12-20 00:00:01!)
    q_orig = "SELECT id FROM orders WHERE DATE_TRUNC('day', created_at) <= TIMESTAMP '2025-12-20 00:00:00'"
    q_bug = "SELECT id FROM orders WHERE created_at <= TIMESTAMP '2025-12-20 00:00:00'"
    q_fix = "SELECT id FROM orders WHERE created_at < TIMESTAMP '2025-12-21 00:00:00'"

    r_bug = prove_equivalence(q_orig, q_bug, schema, bound=2)
    assert r_bug.status == ProofStatus.COUNTEREXAMPLE_FOUND
    assert r_bug.duckdb_confirmed is True

    r_fix = prove_equivalence(q_orig, q_fix, schema, bound=2)
    assert r_fix.status == ProofStatus.ALGEBRAICALLY_PROVEN
    assert differential_fuzz(q_orig, q_fix, schema, trials=150) is None

    # EXTRACT(YEAR/MONTH/DAY) algebraic proof + differential fuzzing across leap/month boundaries
    q_ext = (
        "SELECT id FROM orders WHERE EXTRACT(YEAR FROM created_at) = 2025 "
        "AND EXTRACT(MONTH FROM created_at) = 12 AND EXTRACT(DAY FROM created_at) >= 20"
    )
    q_rng = (
        "SELECT id FROM orders WHERE created_at >= TIMESTAMP '2025-12-20 00:00:00' "
        "AND created_at < TIMESTAMP '2026-01-01 00:00:00'"
    )
    r_ext = prove_equivalence(q_ext, q_rng, schema, bound=2)
    assert r_ext.status == ProofStatus.ALGEBRAICALLY_PROVEN
    assert r_ext.rule_name == "A7_date_extractor_to_range"
    assert differential_fuzz(q_ext, q_rng, schema, trials=200) is None


def test_union_distinct_vs_union_all_and_or_split_null_guard() -> None:
    schema = _base_schema()
    # UNION vs UNION ALL bug caught when branches overlap
    u1 = "SELECT id FROM orders WHERE amount > 0 UNION SELECT id FROM orders WHERE customer_id = 1"
    u2 = "SELECT id FROM orders WHERE amount > 0 UNION ALL SELECT id FROM orders WHERE customer_id = 1"
    r_u = prove_equivalence(u1, u2, schema, bound=2)
    assert r_u.status == ProofStatus.COUNTEREXAMPLE_FOUND
    assert r_u.duckdb_confirmed is True

    # OR -> UNION ALL with NULL guard proven unboundedly; without NULL guard caught!
    o_orig = "SELECT id, amount FROM orders WHERE amount >= 10 OR customer_id = 1"
    o_safe = (
        "SELECT id, amount FROM orders WHERE amount >= 10 "
        "UNION ALL SELECT id, amount FROM orders WHERE customer_id = 1 AND (amount < 10 OR amount IS NULL)"
    )
    o_bug = (
        "SELECT id, amount FROM orders WHERE amount >= 10 "
        "UNION ALL SELECT id, amount FROM orders WHERE customer_id = 1 AND amount < 10"
    )
    assert prove_equivalence(o_orig, o_safe, schema, bound=2).status == ProofStatus.ALGEBRAICALLY_PROVEN
    assert differential_fuzz(o_orig, o_safe, schema, trials=200) is None
    r_obug = prove_equivalence(o_orig, o_bug, schema, bound=2)
    assert r_obug.status == ProofStatus.COUNTEREXAMPLE_FOUND
    assert r_obug.duckdb_confirmed is True


def test_row_number_qualify_snowplow_pushdown_and_tie_guard() -> None:
    s = Schema(
        tables={
            "users": TableSpec(
                "users",
                (ColumnSpec("uid", "INT", False),),
                primary_key=("uid",),
            ),
            "consents": TableSpec(
                "consents",
                (
                    ColumnSpec("cid", "INT", False),
                    ColumnSpec("uid", "INT", True),
                    ColumnSpec("ts", "INT", True),
                    ColumnSpec("ver", "STRING", True),
                ),
                primary_key=("cid",),
            ),
        }
    )
    q1 = (
        "WITH lc AS (SELECT uid, ver, ROW_NUMBER() OVER (PARTITION BY uid ORDER BY ts DESC, cid DESC) AS rn FROM consents) "
        "SELECT u.uid, lc.ver FROM users u LEFT JOIN lc ON u.uid = lc.uid WHERE lc.rn = 1 OR lc.uid IS NULL"
    )
    q2 = (
        "WITH lc AS (SELECT uid, ver FROM consents QUALIFY ROW_NUMBER() OVER (PARTITION BY uid ORDER BY ts DESC, cid DESC) = 1) "
        "SELECT u.uid, lc.ver FROM users u LEFT JOIN lc ON u.uid = lc.uid"
    )
    res_ok = prove_equivalence(q1, q2, s, bound=2)
    assert res_ok.status == ProofStatus.BOUNDED_VERIFIED
    assert differential_fuzz(q1, q2, s, trials=150) is None

    # Buggy rn = 2 pushdown caught!
    q1_bad = q1.replace("lc.rn = 1", "lc.rn = 2")
    q2_bad = q2.replace("= 1", "= 2")
    res_bad = prove_equivalence(q1_bad, q2_bad, s, bound=2)
    assert res_bad.status == ProofStatus.COUNTEREXAMPLE_FOUND
    assert res_bad.duckdb_confirmed is True

    # Non-unique ORDER BY (without cid tiebreaker) fails closed!
    q_nondet = "SELECT cid FROM consents QUALIFY ROW_NUMBER() OVER (PARTITION BY uid ORDER BY ts DESC) = 1"
    res_nd = prove_equivalence(q_nondet, q_nondet, s, bound=2, use_algebraic=False)
    assert res_nd.status == ProofStatus.UNSUPPORTED


def test_unsupported_clause_fails_closed() -> None:
    schema = _base_schema(customers_unique=True)
    q1 = "SELECT o.id FROM orders o ORDER BY o.id LIMIT 5"
    q2 = "SELECT o.id FROM orders o"
    res = prove_equivalence(q1, q2, schema, bound=2)
    assert res.status == ProofStatus.UNSUPPORTED

    # Ordering on STRING fails closed
    q_str1 = "SELECT o.id FROM orders o WHERE o.status > 'a'"
    q_str2 = "SELECT o.id FROM orders o WHERE o.status >= 'b'"
    assert prove_equivalence(q_str1, q_str2, schema, bound=2).status == ProofStatus.UNSUPPORTED


def test_rewrite_gate_respects_unique_constraint() -> None:
    sql = "SELECT o.id, o.amount FROM orders o LEFT JOIN customers c ON o.customer_id = c.id"

    with_uk = only_verified(verify_rewrites(sql, _base_schema(customers_unique=True), bound=3))
    assert len(with_uk) == 1
    assert with_uk[0].verification.status == ProofStatus.ALGEBRAICALLY_PROVEN
    assert "LEFT JOIN" not in with_uk[0].rewritten_sql.upper()

    without_uk = only_verified(verify_rewrites(sql, _base_schema(customers_unique=False), bound=3))
    assert without_uk == []
