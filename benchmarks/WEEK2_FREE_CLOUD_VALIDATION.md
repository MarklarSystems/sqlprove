# Week 2 Zero-Dollar Cloud Validation Guide (BigQuery Sandbox + Snowflake Trial)

**Total Cost:** **`$0`** (no credit card required for either platform).  
**Time Required:** ~5–10 minutes total.

Both scripts benchmark the **exact 11 formally verified rewrite patterns** (`A2`–`A9` + `P1c`) discovered across real public dbt repos in Days 1–7, using synthetic tables sized to trigger real warehouse partitioning, clustering, micro-partition pruning, CTE inlining, and hash-aggregation costs while staying well inside free quotas.

---

## Option 1: Google BigQuery Sandbox (`$0`, no credit card)

1. Go to [console.cloud.google.com/bigquery](https://console.cloud.google.com/bigquery) with any Google account and activate the free **BigQuery Sandbox** (skip billing / no credit card).
2. *(Recommended)* In the SQL editor toolbar, click **More → Query settings** and **uncheck "Use cached results"**.
3. Open [`week2_bigquery_bench.sql`](week2_bigquery_bench.sql), copy-paste the entire file into BigQuery Studio, and click **Run**.
   - Creates ~2.2 GB total across 5 tables + 1 view (well under the 10 GB Sandbox storage limit) and processes ~15 GB total (<2% of the 1 TB/month free tier).
   - *(Note: If your project defaults to EU instead of US, replace `location = 'US'` with `location = 'EU'` and `` `region-us` `` with `` `region-eu` ``.)*
4. When it finishes (~1–2 minutes), click the final result tab (**Part 3**) and copy-paste the comparison table (`case_id`, `before_mb_billed`, `after_mb_billed`, `billed_saved_pct`, `before_slot_ms`, `after_slot_ms`, `slot_saved_pct`, `any_cache_hit`).

---

## Option 2: Snowflake 30-Day Free Trial (`$0`, no credit card)

1. Sign up for the free 30-day trial ($400 free credits, no credit card) at [signup.snowflake.com](https://signup.snowflake.com/) (Enterprise or Standard edition, any cloud/region).
2. In Snowsight, open a new **SQL Worksheet** and make sure a warehouse (e.g., `COMPUTE_WH`, `X-SMALL`) is selected in the top-right dropdown.
3. Open [`week2_snowflake_bench.sql`](week2_snowflake_bench.sql), copy-paste the entire file into the worksheet, click the small arrow next to the **Run (▶)** button, and choose **Run All**.
   - Disables result caching automatically (`USE_CACHED_RESULT = FALSE`).
   - Builds ~100 real micro-partitions per table (~6M rows each) and uses ~$0.15 of your $400 free credits (~2–3 minutes total).
4. Copy-paste the final **Part 3** comparison table (`case_id`, `before_mb_scanned`, `after_mb_scanned`, `bytes_saved_pct`, `before_ms`, `after_ms`, `time_saved_pct`).

---

## What Counts as a Live Cloud "GO" Signal?

When you paste the results back, we're checking whether **native BigQuery / Snowflake planners** fail to eliminate the same cost patterns DuckDB missed:
- **BigQuery On-Demand (`billed_saved_pct`) & Editions (`slot_saved_pct`):** Look for **≥25–80% reductions** across ≥4–5 pattern families (especially `C01` cross-view dead join, `C03` FK dead join, `C04`–`C06` `COALESCE` clustering, `C07` `OR`→`UNION ALL`, `C08` `EXTRACT` partition pruning, `C09` repeated CTE `UNION ALL`, `C10`–`C11` multi-scan collapse).
- **Snowflake (`bytes_saved_pct` & `time_saved_pct`):** Same check on real micro-partition scanning & execution time.
- **Honest Kill Check:** If BigQuery & Snowflake's native planners already eliminate >90% of the savings we measured in DuckDB, we'll know immediately for **$0** instead of spending months building a product nobody needs.
