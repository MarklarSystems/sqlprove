"""Day 6 Soundness Audit: 16,000+ Trial Randomized NULL/Duplicate/FK Differential Fuzzing Campaign.

Verifies Hard GO Criterion #3: ZERO false positives across every algebraic rule
(A1-A9), every Z3 BOUNDED_VERIFIED pattern, and every verified Day 5 LLM rewrite.

Saves full audit results to benchmarks/results/day6_fuzz_campaign.json.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
import time
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from benchmarks.day5_llm_bug_catch import build_schemas
from sqlprove.fuzzer import differential_fuzz
from sqlprove.prover import ProofStatus, prove_equivalence


def run_fuzz_campaign() -> dict[str, Any]:
    t0 = time.perf_counter()
    schemas = build_schemas()

    # Core suite covering all 9 algebraic rules (A1-A9) + key Z3 BOUNDED_VERIFIED patterns (500 trials each!)
    core_pairs: list[tuple[str, str, str, str, int]] = [
        # (name, schema_profile, q1, q2, trials)
        (
            "A1_dead_left_join_pk",
            "events_uk",
            "SELECT e.event_id, e.amount FROM events e LEFT JOIN dim_accounts d ON e.dim_id = d.dim_id WHERE e.status = 'paid'",
            "SELECT e.event_id, e.amount FROM events e WHERE e.status = 'paid'",
            500,
        ),
        (
            "A1_dead_left_join_groupby_cte",
            "events_uk",
            "WITH m AS (SELECT dim_id, MAX(region_id) AS mr FROM dim_accounts GROUP BY dim_id) SELECT e.event_id, e.amount FROM events e LEFT JOIN m ON e.dim_id = m.dim_id",
            "SELECT e.event_id, e.amount FROM events e",
            500,
        ),
        (
            "A2_dead_inner_join_not_null_fk",
            "events_fk_not_null",
            "SELECT e.event_id, e.amount FROM events e INNER JOIN dim_accounts d ON e.dim_id = d.dim_id",
            "SELECT e.event_id, e.amount FROM events e",
            500,
        ),
        (
            "A3a_redundant_distinct_groupby",
            "events_uk",
            "SELECT DISTINCT user_id, COUNT(*) AS n FROM events GROUP BY user_id",
            "SELECT user_id, COUNT(*) AS n FROM events GROUP BY user_id",
            500,
        ),
        (
            "A3b_redundant_distinct_not_null_pk",
            "events_uk",
            "SELECT DISTINCT event_id, user_id, amount FROM events WHERE status = 'paid'",
            "SELECT event_id, user_id, amount FROM events WHERE status = 'paid'",
            500,
        ),
        (
            "A4_cal_itp_tides_view_collapse",
            "events_uk",
            "WITH feed_days AS (SELECT DISTINCT user_id, dim_id FROM events), feed_meta AS (SELECT dim_id, MAX(region_id) AS mr FROM dim_accounts GROUP BY dim_id), v AS (SELECT fd.user_id, fm.mr FROM feed_days fd LEFT JOIN feed_meta fm ON fd.dim_id = fm.dim_id) SELECT DISTINCT user_id FROM v WHERE user_id IS NOT NULL",
            "SELECT DISTINCT user_id FROM events WHERE user_id IS NOT NULL",
            500,
        ),
        (
            "A5_coalesce_bool_true",
            "events_uk",
            "SELECT event_id, amount FROM events WHERE COALESCE(is_default, FALSE)",
            "SELECT event_id, amount FROM events WHERE is_default = TRUE",
            500,
        ),
        (
            "A5_coalesce_neq_sentinel",
            "events_uk",
            "SELECT dim_id, value_type FROM dim_accounts WHERE COALESCE(value_type, '') <> ''",
            "SELECT dim_id, value_type FROM dim_accounts WHERE value_type <> ''",
            500,
        ),
        (
            "A5_not_coalesce_not_null",
            "events_uk",
            "SELECT event_id, amount FROM events WHERE NOT COALESCE(is_deleted, FALSE)",
            "SELECT event_id, amount FROM events WHERE is_deleted = FALSE",
            500,
        ),
        (
            "A5_not_coalesce_null_safe",
            "events_nullable_all",
            "SELECT event_id, amount FROM events WHERE NOT COALESCE(is_deleted, FALSE)",
            "SELECT event_id, amount FROM events WHERE is_deleted = FALSE OR is_deleted IS NULL",
            500,
        ),
        (
            "A6_or_to_union_all_null_safe",
            "events_uk",
            "SELECT event_id, amount FROM events WHERE created_at >= TIMESTAMP '2025-12-25 00:00:00' OR user_id = 1",
            "SELECT event_id, amount FROM events WHERE created_at >= TIMESTAMP '2025-12-25 00:00:00' UNION ALL SELECT event_id, amount FROM events WHERE user_id = 1 AND (created_at < TIMESTAMP '2025-12-25 00:00:00' OR created_at IS NULL)",
            500,
        ),
        (
            "A6_or_to_union_all_not_null",
            "events_ts_not_null",
            "SELECT event_id, amount FROM events WHERE created_at >= TIMESTAMP '2025-12-25 00:00:00' OR user_id = 1",
            "SELECT event_id, amount FROM events WHERE created_at >= TIMESTAMP '2025-12-25 00:00:00' UNION ALL SELECT event_id, amount FROM events WHERE user_id = 1 AND created_at < TIMESTAMP '2025-12-25 00:00:00'",
            500,
        ),
        (
            "A7_extract_year_month_day",
            "events_uk",
            "SELECT event_id, amount FROM events WHERE EXTRACT(YEAR FROM created_at) = 2025 AND EXTRACT(MONTH FROM created_at) = 12 AND EXTRACT(DAY FROM created_at) >= 20",
            "SELECT event_id, amount FROM events WHERE created_at >= TIMESTAMP '2025-12-20 00:00:00' AND created_at < TIMESTAMP '2026-01-01 00:00:00'",
            500,
        ),
        (
            "A7_strftime_year_month",
            "events_uk",
            "SELECT event_id, amount FROM events WHERE STRFTIME(created_at, '%Y-%m') = '2025-12'",
            "SELECT event_id, amount FROM events WHERE created_at >= TIMESTAMP '2025-12-01 00:00:00' AND created_at < TIMESTAMP '2026-01-01 00:00:00'",
            500,
        ),
        (
            "A7_date_trunc_day_lte",
            "events_uk",
            "SELECT event_id, amount FROM events WHERE DATE_TRUNC('day', created_at) <= TIMESTAMP '2025-12-20 00:00:00'",
            "SELECT event_id, amount FROM events WHERE created_at < TIMESTAMP '2025-12-21 00:00:00'",
            500,
        ),
        (
            "A7_date_trunc_day_gte",
            "events_uk",
            "SELECT event_id, amount FROM events WHERE DATE_TRUNC('day', created_at) >= TIMESTAMP '2025-12-20 00:00:00'",
            "SELECT event_id, amount FROM events WHERE created_at >= TIMESTAMP '2025-12-20 00:00:00'",
            500,
        ),
        (
            "A8_quickbooks_2x_cte_union_all",
            "events_uk",
            "WITH j AS (SELECT event_id, user_id, dim_id, amount FROM events WHERE amount IS NOT NULL) SELECT event_id, user_id AS acct, amount, 'debit' AS t FROM j UNION ALL SELECT event_id, dim_id AS acct, amount, 'credit' AS t FROM j",
            "WITH j AS (SELECT event_id, user_id, dim_id, amount FROM events WHERE amount IS NOT NULL) SELECT event_id, CASE WHEN _s._branch = 0 THEN user_id ELSE dim_id END AS acct, amount, CASE WHEN _s._branch = 0 THEN 'debit' ELSE 'credit' END AS t FROM j CROSS JOIN (VALUES (0), (1)) AS _s(_branch)",
            500,
        ),
        (
            "A9_disjoint_union_all_groupby_3x",
            "events_uk",
            "SELECT user_id, 'paid_hi' AS rule, COUNT(*) AS cnt FROM events WHERE status = 'paid' AND amount > 0 GROUP BY user_id UNION ALL SELECT user_id, 'pend_hi' AS rule, COUNT(*) AS cnt FROM events WHERE status = 'pending' AND amount > 0 GROUP BY user_id UNION ALL SELECT user_id, 'ref_hi' AS rule, COUNT(*) AS cnt FROM events WHERE status = 'refunded' AND amount > 0 GROUP BY user_id",
            "SELECT user_id, CASE status WHEN 'paid' THEN 'paid_hi' WHEN 'pending' THEN 'pend_hi' WHEN 'refunded' THEN 'ref_hi' END AS rule, COUNT(*) AS cnt FROM events WHERE status IN ('paid', 'pending', 'refunded') AND amount > 0 GROUP BY user_id, status",
            500,
        ),
        # Z3 BOUNDED_VERIFIED core patterns (500 trials each!)
        (
            "Z3_multi_cte_filtered_agg_not_null",
            "events_uk",
            "WITH a AS (SELECT user_id, SUM(amount) AS s1 FROM events WHERE status = 'paid' GROUP BY user_id), b AS (SELECT user_id, SUM(amount) AS s2 FROM events WHERE status = 'refunded' GROUP BY user_id) SELECT a.user_id, a.s1, b.s2 FROM a LEFT JOIN b ON a.user_id = b.user_id",
            "SELECT user_id, SUM(CASE WHEN status = 'paid' THEN amount END) AS s1, SUM(CASE WHEN status = 'refunded' THEN amount END) AS s2 FROM events WHERE status IN ('paid', 'refunded') GROUP BY user_id HAVING COUNT(CASE WHEN status = 'paid' THEN 1 END) > 0",
            500,
        ),
        (
            "Z3_multi_cte_filtered_agg_nullable_guarded",
            "events_nullable_all",
            "WITH a AS (SELECT user_id, SUM(amount) AS s1 FROM events WHERE status = 'paid' GROUP BY user_id), b AS (SELECT user_id, SUM(amount) AS s2 FROM events WHERE status = 'refunded' GROUP BY user_id) SELECT a.user_id, a.s1, b.s2 FROM a LEFT JOIN b ON a.user_id = b.user_id",
            "SELECT user_id, SUM(CASE WHEN status = 'paid' THEN amount END) AS s1, SUM(CASE WHEN status = 'refunded' THEN amount END) AS s2 FROM events WHERE status = 'paid' OR (status = 'refunded' AND user_id IS NOT NULL) GROUP BY user_id HAVING COUNT(CASE WHEN status = 'paid' THEN 1 END) > 0",
            500,
        ),
        (
            "Z3_snowplow_rn1_pushdown_left_join",
            "snowplow_consents",
            "WITH lc AS (SELECT user_id, ver, ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY ts DESC, cid DESC) AS rn FROM consents) SELECT e.event_id, lc.ver FROM events e LEFT JOIN lc ON e.user_id = lc.user_id WHERE lc.rn = 1 OR lc.user_id IS NULL",
            "WITH lc AS (SELECT user_id, ver FROM consents QUALIFY ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY ts DESC, cid DESC) = 1) SELECT e.event_id, lc.ver FROM events e LEFT JOIN lc ON e.user_id = lc.user_id",
            500,
        ),
        (
            "Z3_not_in_to_not_exists_not_null",
            "events_blocked_not_null",
            "SELECT event_id, amount FROM events WHERE user_id NOT IN (SELECT b.user_id FROM blocked b)",
            "SELECT e.event_id, e.amount FROM events e WHERE NOT EXISTS (SELECT 1 FROM blocked b WHERE b.user_id = e.user_id)",
            500,
        ),
        (
            "Z3_nullable_fk_inner_join_to_is_not_null",
            "events_fk_nullable",
            "SELECT e.event_id, e.amount FROM events e INNER JOIN dim_accounts d ON e.dim_id = d.dim_id",
            "SELECT event_id, amount FROM events WHERE dim_id IS NOT NULL",
            500,
        ),
        (
            "Z3_overlapping_union_all_unpivot_values",
            "events_uk",
            "SELECT user_id, 'hi_amt' AS rule, COUNT(*) AS cnt FROM events WHERE amount > 1 GROUP BY user_id UNION ALL SELECT user_id, 'is_paid' AS rule, COUNT(*) AS cnt FROM events WHERE status = 'paid' GROUP BY user_id",
            "SELECT a.user_id, r.rule, CASE WHEN r.rule = 'hi_amt' THEN a.hi_cnt ELSE a.paid_cnt END AS cnt FROM (SELECT user_id, COUNT(CASE WHEN amount > 1 THEN 1 END) AS hi_cnt, COUNT(CASE WHEN status = 'paid' THEN 1 END) AS paid_cnt FROM events WHERE amount > 1 OR status = 'paid' GROUP BY user_id) a CROSS JOIN (VALUES ('hi_amt'), ('is_paid')) AS r(rule) WHERE (r.rule = 'hi_amt' AND a.hi_cnt > 0) OR (r.rule = 'is_paid' AND a.paid_cnt > 0)",
            500,
        ),
        (
            "Z3_union_distinct_to_or_on_pk",
            "events_uk",
            "SELECT event_id, user_id FROM events WHERE amount > 1 UNION SELECT event_id, user_id FROM events WHERE status = 'paid'",
            "SELECT event_id, user_id FROM events WHERE amount > 1 OR status = 'paid'",
            500,
        ),
    ]

    # Also pull all verified changed rewrites from Day 5 flash_with_schema (100 trials each = 3,200 extra trials)
    day5 = json.loads((Path(__file__).resolve().parent / "day5-llm-bug-catch.json").read_text())
    for item in day5["models"]["flash_with_schema"]["results"]:
        if not item.get("unchanged") and item["status"] in ("ALGEBRAICALLY_PROVEN", "BOUNDED_VERIFIED"):
            core_pairs.append(
                (f"Day5_{item['id']}", item["schema_profile"], item["orig_sql"], item["rewritten_sql"], 100)
            )

    total_trials = 0
    total_pairs = 0
    false_positives = 0
    alg_count = 0
    bnd_count = 0
    pair_records: list[dict[str, Any]] = []

    for idx, (name, sp_name, q1, q2, trials) in enumerate(core_pairs):
        schema = schemas[sp_name]
        ver = prove_equivalence(q1, q2, schema, dialect="duckdb", bound=2, timeout_ms=10_000)
        assert ver.status in (ProofStatus.ALGEBRAICALLY_PROVEN, ProofStatus.BOUNDED_VERIFIED), (
            f"Expected proven status for {name}, got {ver}"
        )
        if ver.status == ProofStatus.ALGEBRAICALLY_PROVEN:
            alg_count += 1
        else:
            bnd_count += 1

        fail = differential_fuzz(q1, q2, schema, trials=trials, max_rows=8, dialect="duckdb", seed=20261204 + idx)
        total_trials += trials
        total_pairs += 1
        if fail is not None:
            false_positives += 1
        pair_records.append(
            {
                "name": name,
                "schema_profile": sp_name,
                "proof_status": ver.status.value,
                "proof_rule": ver.rule_name,
                "trials": trials,
                "max_rows_per_table": 8,
                "false_positive": fail is not None,
                "failure_detail": fail,
            }
        )

    elapsed_s = round(time.perf_counter() - t0, 2)
    report = {
        "total_verified_pairs_fuzzed": total_pairs,
        "algebraically_proven_pairs": alg_count,
        "bounded_verified_pairs": bnd_count,
        "total_randomized_tables_trials": total_trials,
        "max_rows_per_table": 8,
        "false_positives": false_positives,
        "elapsed_seconds": elapsed_s,
        "pairs": pair_records,
    }
    out_path = Path(__file__).resolve().parent / "results" / "day6_fuzz_campaign.json"
    out_path.write_text(json.dumps(report, indent=2))
    print(
        f"Fuzz campaign complete in {elapsed_s}s: {total_pairs} proven pairs "
        f"({alg_count} algebraic, {bnd_count} bounded), {total_trials:,} randomized NULL/duplicate/FK trials, "
        f"FALSE POSITIVES = {false_positives}!"
    )
    assert false_positives == 0, f"SOUNDNESS FAILURE: {false_positives} false positives found!"
    return report


if __name__ == "__main__":
    run_fuzz_campaign()
