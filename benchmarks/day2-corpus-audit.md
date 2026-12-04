# Day 2 Corpus Audit & Native-Optimizer Blind-Spot Ranking

**Date:** 2026-12-04  
**Budget Spent:** `$0` (100% local: public GitHub repos + `sqlglot 30.37` + `Z3 5.4.2` + `DuckDB 2.0.1`)  
**Reproducibility:**
- Corpus clone script: [`benchmarks/clone_corpus.py`](clone_corpus.py) → `corpus/repos/MANIFEST.json`
- Corpus & DAG scan output: [`benchmarks/results/day2_corpus_scan.json`](results/day2_corpus_scan.json) and [`benchmarks/results/day2_precision_audit.json`](results/day2_precision_audit.json)
- DuckDB `EXPLAIN (ANALYZE, FORMAT JSON)` planner-gap benchmark: [`benchmarks/day2_planner_gap_bench.py`](day2_planner_gap_bench.py) → [`benchmarks/results/day2_planner_gap.json`](results/day2_planner_gap.json)

---

## Executive Summary & Early Kill-Gate Check

Across **26 cloned public repositories** (**24 distinct dbt repositories** totaling **2,455 dbt model files**, of which **2,060 = 83.9%** parse cleanly into SQL ASTs after Jinja macro preprocessing, plus **99 standard TPC-DS analytical queries**), we inventoried real SQL structures, parsed **484 `schema.yml` files**, traced cross-model `ref()` DAGs, and benchmarked **23 real-world + control query pairs** at 1M-row scale against **DuckDB 2.0.1** (`EXPLAIN (ANALYZE, FORMAT JSON)` measuring pure C++ wall time, CPU time, rows scanned, Parquet row groups, and bytes read).

### Key Empirical Findings
1. **The dbt `schema.yml` metadata blind spot is huge and real:** **20 of 24 dbt repos (83%)** declare `unique` or `unique_combination_of_columns` tests across **809 distinct dbt models (33.1% of all models)**, alongside **1,231 `not_null`** and **93 `relationships`** tests. Because BigQuery and Snowflake do not enforce PK/UK DDL constraints (and dbt runs these as post-build test queries, not enforced DDL), warehouse planners have **zero** access to these guarantees.
2. **Several hypothesized textbook patterns are either rare in real dbt or already solved by DuckDB 2.0.1:**
   - **Rare in real dbt:** `SELECT DISTINCT ... GROUP BY` (`0/2,060`), `NOT IN (SELECT ...)` (`0/2,455`), and strictly standalone single-file dead `LEFT JOIN`s (`0/2,060`). Dead `LEFT JOIN`s occur **across layered dbt views**, not inside a single isolated model file.
   - **Already optimized away by DuckDB 2.0.1 ("fake savings"):** plain `LEFT JOIN` null-rejection in `WHERE` (`P9`), even `WHERE COALESCE(rhs.col, '') != ''` null-rejection (`P7a`), outer `WHERE` over plain CTEs (`P10`), outer `WHERE` on window `PARTITION BY` keys (`P11`), `SELECT *` through columnar views (`P13a`), and monotonic `DATE_TRUNC` / `CAST(ts AS DATE)` / `DATEDIFF` Parquet pruning (`P6a`). Furthermore, naively rewriting `GROUP BY` self-joins into windows (`P2`) or `QUALIFY ROW_NUMBER() = 1` into `ARG_MAX` (`P4`) **regressed** in DuckDB 2.0.1!
3. **Seven genuine, high-frequency patterns beat DuckDB 2.0.1 by 23%–95% on measured bytes read / rows scanned / execution time** across **15+ independent public dbt repos** — *and* every one of them carries a subtle `NULL`, uniqueness, or boundary trap where unverified LLM rewrites silently corrupt results:
   - **Multi-scan collapse (`UNION ALL` / multi-CTE filtered agg / repeated CTEs):** **-66.7% to -75.2% Parquet bytes read** (`-26% to -45%` wall time; `-50%` scans under CTE-inlining).
   - **Dead `LEFT JOIN` elimination across views (`schema.yml` `unique` OR algebraic `GROUP BY` uniqueness):** **-60.2% to -69.9% wall time**, **-72.0% to -93.6% intermediate bytes**.
   - **Redundant `SELECT DISTINCT` over `schema.yml`-unique keys:** **-74.0% wall time**, **-75.8% CPU**, **-76.4% intermediate bytes**.
   - **Disjunctive `OR` → disjoint `UNION ALL` on partitioned/sorted data:** **-98.1% rows scanned**, **-76.6% bytes read**, **-41.7% wall time**.
   - **`COALESCE(bool_col, false)` unwrapping on clustered/partitioned data:** **98 → 2 row groups (-98.0%)**, **-58.1% bytes read**, **-22.8% wall time**.
   - **Non-monotonic date extractors (`EXTRACT(YEAR/MONTH/DAY)`, `STRFTIME`) → range bounds:** **-88.2% to -94.7% bytes read**, **-64.8% to -69.4% wall time**.
   - **Pushing `(l.rn = 1 OR l.key IS NULL)` through `LEFT JOIN`:** **-12.1% to -16.4% wall time**, **-14.9% to -22.6% intermediate bytes** (scaling with fan-out).
4. **Live Z3 proof-of-value caught a bug in our own rewrite on Day 2:** While prototyping `P1c` (merging two filtered `GROUP BY` CTEs joined via `LEFT JOIN` into a single conditional-aggregation pass), `sqlprove`'s Z3 prover returned `COUNTEREXAMPLE_FOUND` (independently confirmed in DuckDB: `Q1=[(None, 0, None)]` vs `Q2=[(None, 0, 0)]`). Why? Because `GROUP BY user_id` groups `NULL` keys together, whereas `LEFT JOIN ON a.user_id = b.user_id` never matches `NULL = NULL` — making the rewrite **unsound unless `user_id` is declared `NOT NULL`** (from dbt `schema.yml`) or guarded!

**Day 2 Kill-Gate Status:** **PROCEED to Days 3–5.** The native optimizer does *not* eliminate the top provable patterns; the signal is strongest at the intersection of **dbt `schema.yml` constraints**, **multi-scan / repeated-CTE collapse**, and **3-valued `NULL`-safe predicate/partition-pruning rewrites**.

---

## 1. Corpus Inventory (26 Repositories, 4,108 `.sql` Files)

Repositories were shallow-cloned (`--depth 1`, sparse-checkout for large monorepos) into gitignored `corpus/repos/` spanning 6 categories and BigQuery, Snowflake, and DuckDB dialects. Non-model files (`macros/`, `tests/`, `integration_tests/`, `snapshots/`, `seeds/`) were excluded via `sqlprove scan --models-only` so DDL/macro scripts do not pollute model statistics.

| Category | Repositories (26 total) | Model Files | Parsed (%) | Primary Dialect |
|---|---|---:|---:|---|
| **Enterprise / Production dbt** | `cal_itp_data_infra` (629), `tuva_core` (337), `dagster_open_platform` (2), `mozilla_mozdbt` (2) | 970 | 891 (91.9%) | BigQuery / Snowflake |
| **Fivetran SaaS Packages (10)** | `shopify` (264), `hubspot` (205), `quickbooks` (148), `netsuite` (108), `zendesk` (100), `stripe` (71), `jira` (63), `github` (47), `salesforce` (28), `ad_reporting` (20) | 1,054 | 876 (83.1%) | Cross-warehouse (BQ/SF) |
| **Warehouse Ops / Governance** | `bqbooster_dbt_bigquery_monitoring` (129), `brooklyn_dbt_artifacts` (47), `elementary_dbt_data_reliability` (30), `select_dbt_snowflake_monitoring` (25) | 231 | 206 (89.2%) | BigQuery / Snowflake |
| **Event / Web Analytics** | `velir_dbt_ga4` (61), `snowplow_dbt_web` (55), `snowplow_dbt_unified` (46), `snowplow_dbt_ecommerce` (20) | 182 | 80 (44.0%)* | BigQuery / Snowflake |
| **Reference dbt** | `jaffle-shop` (13), `jaffle-shop-classic` (5) | 18 | 17 (94.4%) | DuckDB / Generic |
| **Subtotal — Real dbt Repos (24)** | | **2,455** | **2,060 (83.9%)** | |
| **TPC-DS Analytical Benchmark** | `tpcds_duckdb_queries` (99) (+ `tpcds_dbt_duckdb` mirror, not double-counted) | 99 | 99 (100.0%) | DuckDB |

*\*Note: Snowplow and Velir GA4 rely heavily on dynamic Jinja loops (`{% for %}`) and macro-generated SQL blocks (`snowplow_utils.*`, `ga4.*`), explaining their lower static parse rate without `dbt compile`.*

### dbt `schema.yml` Constraint & Materialization Metadata (24 dbt Repos)

| Metadata Signal | Count | Repo Spread | Significance |
|---|---:|---:|---|
| `schema.yml` / model YAML files scanned | 484 | 24 / 24 | Standard dbt metadata surface |
| Models with `unique` or `unique_combination_of_columns` test | **809** (33.1%) | **20 / 24** | **370** single-col `unique` + **476** composite `unique_combination_of_columns` |
| `not_null` column tests declared | **1,231** | **20 / 24** | Unlocks `COALESCE`, `NOT IN`, and `GROUP BY`–`LEFT JOIN` rewrites |
| `relationships` (foreign key) tests declared | **93** | — | Unlocks join-elimination / inner-join strengthening |
| Explicit `partition_by` / `cluster_by` configs | **195** / **102** | — | High-value targets for partition/clustering pruning rewrites |
| Models referencing same `ref()` ≥2× (`multi_same_ref`) | **107** | — | Direct single-model multi-scan candidates |
| Models with diamond `ref()` DAG (`U1`, `U2` share ancestor `A`) | **142** | — | Cross-model redundant-scan candidates |
| Downstream consumers of views/default-views containing `LEFT JOIN`s | **194** | — | Cross-view dead `LEFT JOIN` pruning candidates |

---

## 2. Raw Pattern Inventory (`sqlprove scan --models-only`)

| AST Pattern | dbt Models (of 2,060 parsed) | dbt Repo Spread | TPC-DS (of 99) | Noise-Filtered / Precision Notes |
|---|---:|---:|---:|---|
| `select_star` | 1,312 (63.7%) | 23 / 24 | 22 | View-layer `SELECT *` is pruned by columnar engines; only **materialized table** `SELECT *` (`294` table + `178` incremental models) wastes I/O. |
| `left_join_present` | 435 (21.1%) | 20 / 24 | 9 | `0` strictly unused inside single file; **194** cross-view consumer candidates (`tides_publication_feeds` → `tides_publication_organizations` verified as true `view`). |
| `outer_filter_over_cte` | 361 (17.5%) | 19 / 24 | 21 | Mostly **fake saving** (natively pushed down), except across `LEFT JOIN` / window / materialized barriers. |
| `window_function` | 263 (12.8%) | 15 / 24 | 15 | Includes `ROW_NUMBER()` dedup (`74` AST / `186` raw) and `QUALIFY` (`125` AST / `136` raw). |
| `select_distinct` | 250 (12.1%) | 11 / 24 | 5 | **5** directly confirmed projecting a `schema.yml` single-column `unique` key (`snowplow_dbt_unified`, `snowplow_dbt_web`); `0` paired with `GROUP BY`. |
| `repeated_cte_reference` | 206 (10.0%) | 17 / 24 | 20 | **106** repeated import CTEs (14 repos) + **98** repeated non-trivial CTEs (11 repos). |
| `coalesce_in_where` | 119 (5.8%) | 10 / 24 | 1 | **110+** Fivetran models use `WHERE NOT COALESCE(_fivetran_deleted, false)` or `COALESCE(is_default, false)`; **12** explicit column-wrapping comparisons (`COALESCE(col, '') <> ''`). |
| `union_all` | 88 (4.3%) | 12 / 24 | 17 | **37** models (7 repos) scan the *same* base table/CTE across multiple `UNION ALL` branches (up to **9×** in `cal_itp_data_infra`). |
| `repeated_base_table_scan` | 79 (3.8%) | 11 / 24 | 59 | Noise-filtered (excluding `__dbt_expr`): **44** multi-CTE/self-join + **37** UNION + **3** scalar-subquery agg. |
| `row_number_dedup` | 74 (3.6%) | 9 / 24 | — | **62** CTE+`WHERE rn = 1` (6 repos) + **35** `QUALIFY ROW_NUMBER() = 1` (4 repos). |
| `or_predicate_in_where` | 55 (2.7%) | 10 / 24 | 27 | **45** models (8 repos) have `OR` across *distinct columns* (blocking single-column partition/row-group pruning). |
| `function_wrapped_filter_col` | 54 (2.6%) | 12 / 24 | 17 | **14** models (5 repos) wrap date/timestamp columns (`TIMESTAMP_TRUNC`, `EXTRACT`, `CAST`, `DATEDIFF`, `LAST_DAY`); **27** wrap other columns (`LOWER`, `TRIM`, etc.). |
| `coalesce_in_join_on` | 15 (0.7%) | 8 / 24 | 0 | Blocks hash-join key optimization and introduces NULL-matching traps. |
| `left_join_null_rejected_in_where` | 4 (0.2%) | 3 / 24 | 1 | Already converted to `INNER JOIN` by DuckDB 2.0.1. |
| `distinct_with_group_by` | **0** | 0 / 24 | 0 | Non-existent in scanned corpus. |
| `not_in_subquery` | **0** | 0 / 24 | 0 | Non-existent in scanned dbt models (engineers already use `LEFT JOIN ... IS NULL` or `NOT EXISTS`). |

---

## 3. DuckDB 2.0.1 `EXPLAIN ANALYZE` Planner-Gap Benchmark Results

Every query pair was verified for **exact multiset equivalence** (`EXCEPT ALL` in both directions) on **1,000,000-row** synthetic tables + **100-row-group sorted Parquet files** (`ROW_GROUP_SIZE = 10,000`, simulating BigQuery partitions / Snowflake micro-partitions) with realistic `NULL`s and skew. Timings are medians of 5 runs from DuckDB's native C++ JSON profiler (`query.total_time`, `query.cpu_time`, `query.total_rows_scanned`, `io.total_bytes_read`, `query.total_intermediate_size_bytes`) — eliminating Python `.fetchall()` overhead.

### A. Real Planner Gaps (Ranked by Frequency × Measured Planner Gap × Verification Value)

| Rank | Pattern & Benchmark ID | Real Corpus Spread | Measured DuckDB 2.0.1 Improvement (Orig → Rewritten) | Native Planner Behavior Observed in `EXPLAIN` | Subtle Bug Trap Requiring Formal Proof (Z3) |
|---:|---|---|---|---|---|
| **1** | **Repeated Base-Table / Multi-CTE Scan Collapse** (`P1b`, `P1c`, `P1a`) | **206** repeated-CTE models (**17 repos**), **79** repeated-base-table models (**11 repos**), **59/99** TPC-DS | **P1b (4× UNION ALL):** Bytes read **22.4 → 5.8 MB (-74.0%)**, Row groups **392 → 98 (-75%)**, Wall **63.4 → 46.8 ms (-26.2%)**<br>**P1c (3× filtered CTE agg):** Bytes read **16.7 → 5.6 MB (-66.7%)**, Row groups **294 → 98 (-67%)**, Wall **62.8 → 44.8 ms (-28.5%)**<br>**P1a (2× CTE UNION ALL):** Wall **9.4 → 5.4 ms (-42.5%)**, CPU **-60.0%**; **-50.0% rows scanned** under CTE inlining (BigQuery execution model) | DuckDB executes **4 separate `READ_PARQUET` + 4 `HASH_GROUP_BY`** for `P1b`, **3 `READ_PARQUET` + 3 `HASH_GROUP_BY` + 2 `HASH_JOIN`** for `P1c`, and inlines CTE scans 2× when `NOT MATERIALIZED`. BigQuery also inlines CTEs by default, billing repeated scans. | **Caught live by Z3 on `P1c`!** Collapsing `a LEFT JOIN b ON a.user_id = b.user_id` into single-pass `GROUP BY user_id` **corrupts `NULL` `user_id` groups** (`Q1=[(None,0,None)]` vs `Q2=[(None,0,0)]`) unless `user_id` is `NOT NULL` (dbt `not_null` test) AND requires `HAVING COUNT(CASE WHEN c1 THEN 1 END) > 0`. In `P1b`, overlapping `CASE` branches silently drop multi-matching rows unless mutual exclusion is proven! |
| **2** | **Dead `LEFT JOIN` Elimination Across Views (`schema.yml` `unique` OR `GROUP BY` Uniqueness)** (`P3a`, `P3b`) | **809** `unique`-tested models (**20 repos**), **435** `LEFT JOIN` models (**20 repos**), **194** cross-view consumers | **P3a (view + dbt `unique`):** Wall **11.9 → 4.8 ms (-60.2%)**, CPU **-44.2%**, Interm bytes **-72.0%**, drops `HASH_JOIN` + RHS `SEQ_SCAN`<br>**P3b (Cal-ITP TIDES exact view):** Wall **60.3 → 18.2 ms (-69.9%)**, CPU **-74.4%**, Interm bytes **-93.6%**, drops `HASH_JOIN` + 2 of 3 `HASH_GROUP_BY`s | Without warehouse PK/UK DDL, DuckDB (like BigQuery/Snowflake) **must** execute the `LEFT HASH_JOIN` to preserve potential fan-out. Even in `P3b` where RHS uniqueness is *algebraically provable* from `GROUP BY dim_id`, DuckDB 2.0.1 **still executed the `LEFT HASH_JOIN` + both inner `HASH_GROUP_BY`s**. | Dropping a `LEFT JOIN` without `UNIQUE` on RHS join key silently destroys join-multiplication rows (Z3 + DuckDB confirmed counterexample: 9 rows → 3 rows). |
| **3** | **Redundant `SELECT DISTINCT` Over `schema.yml`-Unique Keys** (`P8`) | **250** `SELECT DISTINCT` models (**11 repos**); **5** immediately confirmed on single-col `unique` keys (`snowplow_dbt_unified`, `snowplow_dbt_web`) | Wall **19.3 → 5.0 ms (-74.0%)**, CPU **-75.8%**, Interm bytes **-76.4%**, eliminates `HASH_GROUP_BY` completely | Warehouse has no DDL uniqueness knowledge, so it executes a full `HASH_GROUP_BY` over all projected columns even when `event_id` has a dbt `unique` test. | Dropping `DISTINCT` on a non-unique subset of columns silently leaks duplicate rows (Z3 + DuckDB confirmed). Also requires verifying no upstream fan-out join broke uniqueness. |
| **4** | **Disjunctive `OR` → Disjoint `UNION ALL` on Partitioned / Clustered Storage** (`P12`) | **55** `OR` models (**10 repos**; **45** cross-column `OR` in **8 repos**) + **27/99** TPC-DS | Rows scanned **1,000,000 → 19,199 (-98.1%)**, Row groups **98 → 23 (-76.5%)**, Bytes read **15.9 → 2.9 MB (-76.6%)**, CPU **-62.3%**, Wall **19.3 → 11.3 ms (-41.7%)** | `WHERE created_at >= X OR user_id = 42` disables Parquet row-group min-max pruning completely (reads all 98 row groups). Rewritten disjoint `UNION ALL` prunes branch 1 to 4 row groups and pushes filters cleanly. | **3-valued `NULL` trap (Z3 + DuckDB confirmed!):** Naive `AND created_at < X` on branch 2 silently **drops rows where `created_at IS NULL AND user_id = 42`** (`Q1=[(1,0)]` vs `Q2=[]`). Must emit `AND (created_at < X OR created_at IS NULL)` unless `created_at` is `NOT NULL`! |
| **5** | **`COALESCE` Unwrapping in `WHERE` Blocking Zone-Map / Partition Pruning** (`P7b`) | **119** `coalesce_in_where` models (**10 repos**); **110+** Fivetran models (`quickbooks`, `netsuite`, `salesforce`, `shopify`, `hubspot`, `zendesk`) | Row groups **98 → 2 (-98.0%)**, Bytes read **304 → 127 KB (-58.1%)**, CPU **-58.7%**, Wall **6.1 → 4.7 ms (-22.8%)** | DuckDB pushes `COALESCE(is_default, FALSE)` into the scan operator as an opaque expression and **scans 98/98 row groups**. Rewriting to `is_default = TRUE` enables min-max pruning to **2/98 row groups**. | **Asymmetric `NULL` trap (Z3 + DuckDB confirmed!):** `COALESCE(x, false) = true` → `x = true` is **always sound**, and `COALESCE(x, '') <> ''` → `x <> ''` is **always sound**, *but* `NOT COALESCE(x, false)` → `x = false` **silently drops `NULL` rows** unless `x` is `NOT NULL`! |
| **6** | **Non-Monotonic / Formatted Date Functions (`EXTRACT`, `STRFTIME`, BQ `TIMESTAMP_TRUNC`) → Direct Range Predicates** (`P6b`, `P6c`) | **54** function-wrapped filters (**12 repos**; **14** date/time functions across **5 repos**) + **17/99** TPC-DS | **P6b (`EXTRACT`):** Row groups **98 → 4 (-95.9%)**, Rows scanned **-96.7%**, Bytes read **-94.7%**, Wall **15.4 → 5.4 ms (-64.8%)**<br>**P6c (`STRFTIME`):** Row groups **98 → 10 (-89.8%)**, Bytes read **-88.2%**, Wall **23.6 → 7.2 ms (-69.4%)** | DuckDB 2.0.1 failed to prune `EXTRACT(YEAR/MONTH/DAY)` and `STRFTIME` (scanning all 98 row groups). *(Note: DuckDB 2.0.1 did prune simple `DATE_TRUNC`/`CAST AS DATE`; BigQuery still fails to prune `TIMESTAMP_TRUNC` partitions in production models like `bqbooster/.../storage_billing_per_hour.sql`.)* | Off-by-one inclusive/exclusive timestamp boundary bugs (`DATE(ts) <= '2025-12-31'` must become `ts < '2026-01-01 00:00:00'`, not `<= '2025-12-31 00:00:00'`) and timezone truncation mismatches. |
| **7** | **Pushing `(l.rn = 1 OR l.key IS NULL)` Through `LEFT JOIN` to Eliminate $M \times K$ Join Fan-Out** (`P5`, `P5b`) | **74–186** `ROW_NUMBER()` dedup models (**9–15 repos**); exact pattern in `snowplow_dbt_web` & `snowplow_dbt_unified` | **P5 (6× fan-out):** Wall **64.5 → 54.0 ms (-16.4%)**, Interm bytes **-14.9%**<br>**P5b (20× fan-out):** Wall **138.9 → 122.0 ms (-12.1%)**, Interm bytes **-22.6%** (eliminates full $M \times K$ pre-filter join) | DuckDB pushed `b.b_rn = 1` below the join, but **could not push `(l.l_rn = 1 OR l.user_id IS NULL)`** across the `LEFT JOIN`, forcing a full join of all RHS rows before filtering `l_rn = 1`. | Sound *only* because (a) every non-empty partition in `l` contains a row with `ROW_NUMBER() = 1`, and (b) equi-join `b.key = l.key` cannot match `l.key IS NULL`. Fails if predicate is `l.rn = 2` (partitions of size 1 would wrongly turn into unmatched NULL rows!). |
| **8** | **Cross-Model Materialized dbt Table `SELECT *` Pruning** (`P13b`) | **1,312** `select_star` models (**23 repos**); **294** `table` + **178** `incremental` models | Bytes read **8.43 → 2.13 MB (-74.8%)**, Interm bytes **-97.4%**, CPU **-90.0%**, Wall **32.7 → 6.0 ms (-81.7%)** (40 cols → 2 cols) | Columnar planners prune unused columns across *views* (`P13a`: 0% gap), **never across materialized dbt table boundaries**, since each model compiles to a separate `CREATE TABLE` DDL. | Not single-query equivalence; requires whole-DAG consumer column liveness proof (preserving all downstream mart outputs). Lower priority than single/view-unfolded query equivalence in Week 1. |

---

### B. Measured "Fake Savings" & Regressions (What NOT to Target)

Testing controls in DuckDB 2.0.1 saved us from chasing **eight** illusory or counterproductive rewrites:

| Benchmark ID | Pattern Tested | Measured Result (Wall / Bytes) | Verdict & Why |
|---|---|---|---|
| `P6a_date_trunc_on_partition_col` | `DATE_TRUNC('day', ts) >= ...` on Parquet | Wall `-11.5%` (noise), Bytes `0.0%` (4 vs 4 RG) | **Already pruned in DuckDB 2.0.1** (and `CAST(ts AS DATE) >=` / `DATEDIFF` also pruned to 4 RG). *Still relevant on BigQuery/Snowflake where `TIMESTAMP_TRUNC` blocks partition pruning, so validate on BigQuery dry-run post-Day 7.* |
| `P7a_coalesce_null_rejecting_left_join` | `LEFT JOIN ... WHERE COALESCE(rhs.val, '') != ''` | Wall `+1.3%`, Plan: `INNER` in both! | **DuckDB 2.0.1 already deduced null-rejection through `COALESCE`** and converted `LEFT JOIN` → `INNER JOIN`. (The remaining win is pruning `COALESCE` on the scan filter itself, covered by `P7b`.) |
| `P9_plain_null_rejecting_left_join_control` | `LEFT JOIN ... WHERE rhs.col IN (...)` | Plan: `INNER` in both | **Fake saving** — standard outer-to-inner join reduction already built into DuckDB/BigQuery/Snowflake. |
| `P10_outer_filter_over_plain_cte_control` | Outer `WHERE` over plain CTE | Bytes `0.0%` (4 vs 4 RG) | **Fake saving** — standard predicate pushdown already handled natively. |
| `P11_outer_filter_on_window_partition_key` | `WHERE user_id <= 500 AND rn = 1` outside window | Rows `0.0%`, Plan: `PERFECT_HASH_GROUP_BY` + `SEMI JOIN` | **Already optimized in DuckDB 2.0.1** — pushes `PARTITION BY` filter below window AND rewrites `ROW_NUMBER() = 1` into top-1 semi-join. |
| `P13a_select_star_via_view_control` | `SELECT *` inside a view/CTE on Parquet | Bytes `0.0%`, CPU `0.0%` | **Fake saving on columnar views** — DuckDB/BigQuery/Snowflake all perform column pruning through views. |
| `P4_row_number_dedup_vs_arg_max` | `QUALIFY ROW_NUMBER() = 1` → `GROUP BY + ARG_MAX` | Wall **-13.8% slower**, Interm **-43.3% worse** | **Regression in DuckDB 2.0.1** when multiple `ARG_MAX(..., (ts, id))` tuples are aggregated. Only eliminate dedup when `schema.yml` proves uniqueness. |
| `P2_groupby_self_join_to_window` | `GROUP BY` self-join → `MIN/MAX OVER (PARTITION BY)` | Wall **-75.9% slower**, Bytes **-108.9% worse** | **Regression in DuckDB 2.0.1** — DuckDB lowered the window back into a `HASH_GROUP_BY` + `HASH_JOIN` *without* pushing the downstream `WHERE` filter into one Parquet scan! |
| `P1d_cal_itp_3x_scan_latest_auth_to_1x` | 3× CTE scan + 2× `QUALIFY` → 1× scan + 2× window | Wall **-14.0% slower**, Bytes `-1.5%`, Interm `+39.2%` | **DuckDB materialized the `auth` CTE** (1 Parquet read, 3 in-memory `CTE_SCAN`s), so collapsing scans didn't save I/O in DuckDB (though it saves 2× full table scans on BigQuery where CTEs are inlined). Always gate rewrites with engine cost measurement! |

---

## 4. Concrete Real-World Model Examples Found Across Independent Repos

To verify cross-repo generality (Day 7 GO gate requires **≥5 independent public dbt repos**), here are concrete production models across **8 independent repositories** directly matching our top ranked planner gaps:

1. **`cal_itp_data_infra`** (BigQuery production transit warehouse):
   - [`tides_publication_feeds.sql`](../corpus/repos/cal_itp_data_infra/warehouse/models/mart/tides/tides_publication_feeds.sql) (`view`) → [`tides_publication_organizations.sql`](../corpus/repos/cal_itp_data_infra/warehouse/models/mart/tides/tides_publication_organizations.sql) — **Rank #2 (`P3b` exact)**: dead `LEFT JOIN` to `GROUP BY` CTE + redundant inner 4-col `SELECT DISTINCT` (**-69.9% wall time, -93.6% interm bytes**).
   - [`fct_ntd_rr20_service_checks.sql`](../corpus/repos/cal_itp_data_infra/warehouse/models/mart/ntd_validation/fct_ntd_rr20_service_checks.sql) — **Rank #1 (`P1b`)**: scans the same upstream table **9×** via `UNION ALL`.
   - [`int_payments__latest_authorisations_by_aggregation.sql`](../corpus/repos/cal_itp_data_infra/warehouse/models/intermediate/payments/int_payments__latest_authorisations_by_aggregation.sql) — **Rank #1 (BigQuery CTE inlining)**: references `auth` 3× with 2 `QUALIFY ROW_NUMBER()` + 2 `LEFT JOIN`s.
2. **`fivetran_dbt_quickbooks`** (Fivetran SaaS accounting):
   - [`int_quickbooks__bill_double_entry.sql`](../corpus/repos/fivetran_dbt_quickbooks/models/double_entry_transactions/int_quickbooks__bill_double_entry.sql) (and 10+ sibling double-entry models) — **Rank #1 (`P1a`)**: multi-join `bill_join` CTE referenced 2× in `UNION ALL` (**-42.5% wall, -60.0% CPU, -50% scans under CTE-inlining**).
   - 33 models with `WHERE NOT COALESCE(_fivetran_deleted, false)` — **Rank #5 (`P7b`)**.
3. **`fivetran_dbt_shopify`** / **`fivetran_dbt_netsuite`** / **`fivetran_dbt_salesforce`** (3 independent Fivetran SaaS packages):
   - [`int_shopify_gql__customer.sql`](../corpus/repos/fivetran_dbt_shopify/models/graphql/intermediate/base/int_shopify_gql__customer.sql) (`WHERE COALESCE(is_default, false)`), [`int_shopify_gql__discounts_abandoned_checkouts.sql`](../corpus/repos/fivetran_dbt_shopify/models/graphql/intermediate/int_shopify_gql__discounts_abandoned_checkouts.sql) (`WHERE COALESCE(discount_application.value_type, '') != ''`), plus 36 NetSuite and 25 Salesforce models with `COALESCE` in `WHERE` — **Rank #5 (`P7b`)**.
4. **`snowplow_dbt_web`** & **`snowplow_dbt_unified`** (2 event-analytics repos):
   - [`snowplow_unified_consent_cmp_stats.sql`](../corpus/repos/snowplow_dbt_unified/models/optional_modules/consent/snowplow_unified_consent_cmp_stats.sql) & `snowplow_web_pv_channel_engagement.sql` — **Rank #3 (`P8` exact)**: `SELECT DISTINCT` over `event_id` declared `unique` in `schema.yml` (**-74.0% wall, -76.4% interm bytes**), plus `cmp_events` reading `events` CTE without using its `LAST_VALUE` window column.
   - [`snowplow_web_consent_users.sql`](../corpus/repos/snowplow_dbt_web/models/optional_modules/consent/snowplow_web_consent_users.sql) — **Rank #7 (`P5` exact)**: `WHERE (l.latest_consent_event_by_user_rank = 1 OR l.domain_userid IS NULL)` outside `LEFT JOIN`.
5. **`bqbooster_dbt_bigquery_monitoring`** (BigQuery cost monitoring):
   - [`write_only_tables.sql`](../corpus/repos/bqbooster_dbt_bigquery_monitoring/models/monitoring/storage/datamart/table/write_only_tables.sql) — **Rank #4 (`P12`)**: `r.last_read_date IS NULL OR CAST(r.last_read_date AS TIMESTAMPTZ) < ...`.
   - [`storage_billing_per_hour.sql`](../corpus/repos/bqbooster_dbt_bigquery_monitoring/models/monitoring/storage/datamart/billing/storage_billing_per_hour.sql) — **Rank #6**: `TIMESTAMP_TRUNC(usage_start_time, HOUR) >= ...` on a partitioned billing export table.
   - [`write_ingestion_errors_analysis.sql`](../corpus/repos/bqbooster_dbt_bigquery_monitoring/models/monitoring/storage/datamart/write_ingestion/write_ingestion_errors_analysis.sql) & [`most_repeated_jobs.sql`](../corpus/repos/bqbooster_dbt_bigquery_monitoring/models/monitoring/compute/datamart/job/most_repeated_jobs.sql) — **Rank #1 (`P1b`/`P1c`)**.
6. **`brooklyn_dbt_artifacts`** (dbt warehouse observability):
   - [`fct_dbt__consumption_daily_detail.sql`](../corpus/repos/brooklyn_dbt_artifacts/models/fct_dbt__consumption_daily_detail.sql) — **Rank #1 (`P1b`)**: scans `stg_dbt__model_executions` 2× across `UNION ALL`.
   - [`fct_dbt__model_performance.sql`](../corpus/repos/brooklyn_dbt_artifacts/models/fct_dbt__model_performance.sql) — **Rank #1**: non-trivial `daily` aggregated CTE referenced 3×.
   - [`fct_dbt__run_health_daily.sql`](../corpus/repos/brooklyn_dbt_artifacts/models/fct_dbt__run_health_daily.sql) — **Rank #4 (`P12`)**: `is_error = 1 OR is_failure = 1`.
7. **`tuva_core`** (Healthcare claims analytics — 337 models):
   - 52 `repeated_cte_reference`, 42 `repeated_base_table_scan`, 171 `select_distinct`, 21 `or_predicate_in_where`, 12 `function_wrapped_filter_col`. *(Audit note: `encounters__stg_medical_claim` is configured `materialized: table` in `encounter_models.yml`, so its 9 unused `LEFT JOIN`s are table-build overhead rather than view-unfolding overhead — caught by inspecting `encounter_models.yml`.)*

---

## 5. Days 3–5 Engineering Priorities (Directly Driven by Day 2 Findings)

To pass the Day 7 Go/Kill gate cleanly, Days 3–5 should focus **strictly** on the top 6 ranked gaps (ignoring fake savings):

1. **Ingest dbt `schema.yml` constraints into `Schema` (`src/sqlprove/schema.py`):** Parse `unique`, `unique_combination_of_columns`, `not_null`, and `relationships` directly from dbt YAML files so `sqlprove` automatically knows the constraints that warehouses lack.
2. **Extend `src/sqlprove/prover.py` for the real Day 2 operators:**
   - Add `HAVING`, `MIN`, `MAX`, `COUNT(CASE WHEN ...)`, `IS NOT NULL`, string/boolean domain encoding, `UNION DISTINCT`, and `CROSS JOIN VALUES` (needed for `P1a`, `P1b`, `P1c`, `P7b`).
   - Add **explicit `ALGEBRAICALLY_PROVEN`** unbounded sound rules alongside Z3 `BOUNDED_VERIFIED(k)`:
     - Dead `LEFT JOIN` elimination when RHS join key is `UNIQUE`/`PK` **or** produced by `GROUP BY` on the exact join keys (`P3a`, `P3b`).
     - Redundant `SELECT DISTINCT` elimination when projected columns cover a `UNIQUE`/`PK` or `GROUP BY` key (`P8`).
     - Inner `SELECT DISTINCT` elimination beneath an outer `SELECT DISTINCT` (`P3b`).
     - `COALESCE(col, sentinel) <> sentinel` → `col <> sentinel` and `COALESCE(bool_col, FALSE)` → `bool_col = TRUE` (`P7b`).
     - `OR` → disjoint `UNION ALL` with exact 3-valued `NULL` guard (`P12`).
     - Monotonic date-extractor range bounds (`EXTRACT`, `STRFTIME`, `TIMESTAMP_TRUNC`) with exact half-open intervals (`P6b`, `P6c`).
3. **Add verified rewrite generators in `src/sqlprove/rewrites.py` gated by BOTH formal proof AND DuckDB `EXPLAIN ANALYZE` cost check:** Never emit a rewrite that slows down the engine (avoiding `P2`/`P4`-style regressions!).
4. **Build the Day 5 LLM Bug-Catch Benchmark (`benchmarks/day5-llm-bug-catch.json`):** Test 30–50 real queries from the cloned repos against realistic LLM rewrite proposals covering the exact traps discovered on Day 2 (`P1c` `NULL` group-key join mismatch, `P12` missing `IS NULL` guard in `OR`→`UNION ALL`, `P7b` `NOT COALESCE(x, false)` → `x = false` dropping `NULL`s, `P3a` dropping `LEFT JOIN` without `unique`, `P8` dropping `DISTINCT` on non-unique key, `P6` off-by-one `<=` timestamp boundary).
