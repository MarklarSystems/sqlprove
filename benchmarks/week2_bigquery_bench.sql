/* ======================================================================
   sqlprove — Week 2 $0 Live BigQuery Sandbox Validation Benchmark
   Storage: ~2.2 GB (<10 GB cap) | Scan: ~15 GB (<2% of 1 TB/mo free)
   Paste in BigQuery Studio (sqlprove-sandbox) and click Run.
   If your project is EU, change 'US' -> 'EU' and region-us -> region-eu.
   ====================================================================== */

/* PART 1: CREATE SCHEMA & TABLES (~2.2 GB total, 2M rows/fact table) */
CREATE SCHEMA IF NOT EXISTS sqlprove_bench
OPTIONS (location = 'US');

CREATE OR REPLACE TABLE sqlprove_bench.facts_part_ts
PARTITION BY DATE(created_at)
CLUSTER BY user_id AS
WITH ids AS (
  SELECT (a - 1) * 1000 + b AS id
  FROM UNNEST(GENERATE_ARRAY(1, 2000)) AS a
  CROSS JOIN UNNEST(GENERATE_ARRAY(1, 1000)) AS b
)
SELECT
  id AS event_id,
  MOD(id, 50000) + 1 AS user_id,
  MOD(id, 400000) + 1 AS dim_id,
  MOD(id, 20) + 1 AS acct_a,
  MOD(id, 20) + 21 AS acct_b,
  CASE
    WHEN MOD(id, 20) = 0 THEN NULL
    WHEN MOD(id, 100) = 1 THEN TRUE
    ELSE FALSE
  END AS is_default,
  CASE
    WHEN MOD(id, 20) = 0 THEN NULL
    WHEN MOD(id, 5) = 0 THEN FALSE
    ELSE TRUE
  END AS is_deleted_archive,
  CASE
    WHEN MOD(id, 20) = 0 THEN NULL
    WHEN MOD(id, 5) = 0 THEN 'rt'
    ELSE 'schedule'
  END AS dataset_type,
  CASE
    WHEN MOD(id, 20) = 0 THEN NULL
    WHEN MOD(id, 10) = 0 THEN 'percent'
    ELSE ''
  END AS value_type,
  CASE MOD(id, 4)
    WHEN 0 THEN 'web'
    WHEN 1 THEN 'ios'
    WHEN 2 THEN 'android'
    ELSE 'api'
  END AS channel,
  TIMESTAMP_ADD(
    TIMESTAMP '2027-01-01 00:00:00 UTC',
    INTERVAL DIV((id - 1) * 31536000, 2000000) SECOND
  ) AS created_at,
  MOD(id, 1000) AS amount,
  CONCAT(
    TO_HEX(SHA256(CAST(id AS STRING))),
    TO_HEX(SHA256(CAST(id + 10000000 AS STRING))),
    TO_HEX(SHA256(CAST(id + 20000000 AS STRING)))
  ) AS payload
FROM ids;

CREATE OR REPLACE TABLE sqlprove_bench.facts_clust_default
CLUSTER BY is_default, event_id AS
SELECT * FROM sqlprove_bench.facts_part_ts;

CREATE OR REPLACE TABLE sqlprove_bench.facts_clust_deleted
CLUSTER BY is_deleted_archive, event_id AS
SELECT * FROM sqlprove_bench.facts_part_ts;

CREATE OR REPLACE TABLE sqlprove_bench.facts_clust_dtype
CLUSTER BY dataset_type, event_id AS
SELECT * FROM sqlprove_bench.facts_part_ts;

CREATE OR REPLACE TABLE sqlprove_bench.dims
CLUSTER BY dim_id AS
WITH ids AS (
  SELECT (a - 1) * 1000 + b AS id
  FROM UNNEST(GENERATE_ARRAY(1, 400)) AS a
  CROSS JOIN UNNEST(GENERATE_ARRAY(1, 1000)) AS b
)
SELECT
  id AS dim_id,
  CONCAT('org_', CAST(MOD(id, 500) AS STRING)) AS org_name,
  MOD(id, 10) AS region_id,
  CONCAT(
    TO_HEX(SHA256(CAST(id AS STRING))),
    TO_HEX(SHA256(CAST(id + 5000000 AS STRING)))
  ) AS dim_payload
FROM ids;

CREATE OR REPLACE VIEW sqlprove_bench.v_tides_feeds AS
WITH feed_days AS (
  SELECT DISTINCT
    DATE(created_at) AS service_date,
    user_id,
    dim_id,
    payload
  FROM sqlprove_bench.facts_part_ts
),
feed_meta AS (
  SELECT
    dim_id,
    MAX(region_id) AS max_reg,
    ANY_VALUE(dim_payload) AS meta_payload
  FROM sqlprove_bench.dims
  GROUP BY dim_id
)
SELECT
  fd.service_date,
  fd.user_id,
  fm.max_reg,
  fm.meta_payload
FROM feed_days fd
LEFT JOIN feed_meta fm
  ON fd.dim_id = fm.dim_id;

/* Sanity check: must show 2000000 rows (confirms 0 expired partitions) */
SELECT COUNT(*) AS verify_facts_rows
FROM sqlprove_bench.facts_part_ts;

/* PART 2: 11 FORMALLY PROVEN BEFORE / AFTER PAIRS (22 QUERIES) */

/* C01 (A4 ALGEBRAICALLY_PROVEN): cal_itp_data_infra TIDES view collapse */
SELECT /* BENCH:C01_A4_BEFORE */
  'C01_A4_BEFORE' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(user_id) AS sum_amt,
  0 AS sum_len
FROM (
  SELECT DISTINCT user_id
  FROM sqlprove_bench.v_tides_feeds
  WHERE user_id IS NOT NULL
);

SELECT /* BENCH:C01_A4_AFTER */
  'C01_A4_AFTER' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(user_id) AS sum_amt,
  0 AS sum_len
FROM (
  SELECT DISTINCT user_id
  FROM sqlprove_bench.facts_part_ts
  WHERE user_id IS NOT NULL
);

/* C02 (A3b ALGEBRAICALLY_PROVEN): snowplow_dbt redundant DISTINCT on PK */
SELECT /* BENCH:C02_A3B_BEFORE */
  'C02_A3B_BEFORE' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(amount) AS sum_amt,
  SUM(BYTE_LENGTH(payload)) AS sum_len
FROM (
  SELECT DISTINCT event_id, user_id, created_at, amount, payload
  FROM sqlprove_bench.facts_part_ts
  WHERE dataset_type = 'schedule'
);

SELECT /* BENCH:C02_A3B_AFTER */
  'C02_A3B_AFTER' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(amount) AS sum_amt,
  SUM(BYTE_LENGTH(payload)) AS sum_len
FROM (
  SELECT event_id, user_id, created_at, amount, payload
  FROM sqlprove_bench.facts_part_ts
  WHERE dataset_type = 'schedule'
);

/* C03 (A2 ALGEBRAICALLY_PROVEN): jaffle-shop dead INNER JOIN via FK */
SELECT /* BENCH:C03_A2_BEFORE */
  'C03_A2_BEFORE' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(amount) AS sum_amt,
  SUM(BYTE_LENGTH(payload)) AS sum_len
FROM (
  SELECT f.event_id, f.amount, f.payload
  FROM sqlprove_bench.facts_part_ts f
  INNER JOIN sqlprove_bench.dims d
    ON f.dim_id = d.dim_id
  WHERE f.dataset_type = 'rt'
);

SELECT /* BENCH:C03_A2_AFTER */
  'C03_A2_AFTER' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(amount) AS sum_amt,
  SUM(BYTE_LENGTH(payload)) AS sum_len
FROM (
  SELECT f.event_id, f.amount, f.payload
  FROM sqlprove_bench.facts_part_ts f
  WHERE f.dataset_type = 'rt'
);

/* C04 (A5 ALGEBRAICALLY_PROVEN): fivetran_dbt_shopify COALESCE bool */
SELECT /* BENCH:C04_A5_BOOL_BEFORE */
  'C04_A5_BOOL_BEFORE' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(amount) AS sum_amt,
  SUM(BYTE_LENGTH(payload)) AS sum_len
FROM sqlprove_bench.facts_clust_default
WHERE COALESCE(is_default, FALSE);

SELECT /* BENCH:C04_A5_BOOL_AFTER */
  'C04_A5_BOOL_AFTER' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(amount) AS sum_amt,
  SUM(BYTE_LENGTH(payload)) AS sum_len
FROM sqlprove_bench.facts_clust_default
WHERE is_default = TRUE;

/* C05 (A5 ALGEBRAICALLY_PROVEN): fivetran NOT COALESCE archive table */
SELECT /* BENCH:C05_A5_DEL_BEFORE */
  'C05_A5_DEL_BEFORE' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(amount) AS sum_amt,
  SUM(BYTE_LENGTH(payload)) AS sum_len
FROM sqlprove_bench.facts_clust_deleted
WHERE NOT COALESCE(is_deleted_archive, FALSE);

SELECT /* BENCH:C05_A5_DEL_AFTER */
  'C05_A5_DEL_AFTER' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(amount) AS sum_amt,
  SUM(BYTE_LENGTH(payload)) AS sum_len
FROM sqlprove_bench.facts_clust_deleted
WHERE (is_deleted_archive = FALSE OR is_deleted_archive IS NULL);

/* C06 (A5 ALGEBRAICALLY_PROVEN): cal_itp / shopify COALESCE <> str */
SELECT /* BENCH:C06_A5_STR_BEFORE */
  'C06_A5_STR_BEFORE' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(amount) AS sum_amt,
  SUM(BYTE_LENGTH(payload)) AS sum_len
FROM sqlprove_bench.facts_clust_dtype
WHERE COALESCE(dataset_type, 'schedule') <> 'schedule';

SELECT /* BENCH:C06_A5_STR_AFTER */
  'C06_A5_STR_AFTER' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(amount) AS sum_amt,
  SUM(BYTE_LENGTH(payload)) AS sum_len
FROM sqlprove_bench.facts_clust_dtype
WHERE dataset_type <> 'schedule';

/* C07 (A6 ALGEBRAICALLY_PROVEN): bqbooster OR -> disjoint UNION ALL */
SELECT /* BENCH:C07_A6_OR_BEFORE */
  'C07_A6_OR_BEFORE' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(amount) AS sum_amt,
  SUM(BYTE_LENGTH(payload)) AS sum_len
FROM sqlprove_bench.facts_part_ts
WHERE created_at >= TIMESTAMP '2027-12-15 00:00:00 UTC'
   OR user_id = 42;

SELECT /* BENCH:C07_A6_OR_AFTER */
  'C07_A6_OR_AFTER' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(amount) AS sum_amt,
  SUM(BYTE_LENGTH(payload)) AS sum_len
FROM (
  SELECT amount, payload
  FROM sqlprove_bench.facts_part_ts
  WHERE created_at >= TIMESTAMP '2027-12-15 00:00:00 UTC'
  UNION ALL
  SELECT amount, payload
  FROM sqlprove_bench.facts_part_ts
  WHERE user_id = 42
    AND (
      created_at < TIMESTAMP '2027-12-15 00:00:00 UTC'
      OR created_at IS NULL
    )
);

/* C08 (A7 ALGEBRAICALLY_PROVEN): EXTRACT(YEAR/MONTH) -> range bounds */
SELECT /* BENCH:C08_A7_DATE_BEFORE */
  'C08_A7_DATE_BEFORE' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(amount) AS sum_amt,
  SUM(BYTE_LENGTH(payload)) AS sum_len
FROM sqlprove_bench.facts_part_ts
WHERE EXTRACT(YEAR FROM created_at) = 2027
  AND EXTRACT(MONTH FROM created_at) = 12;

SELECT /* BENCH:C08_A7_DATE_AFTER */
  'C08_A7_DATE_AFTER' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(amount) AS sum_amt,
  SUM(BYTE_LENGTH(payload)) AS sum_len
FROM sqlprove_bench.facts_part_ts
WHERE created_at >= TIMESTAMP '2027-12-01 00:00:00 UTC'
  AND created_at <  TIMESTAMP '2028-01-01 00:00:00 UTC';

/* C09 (A8 ALGEBRAICALLY_PROVEN): quickbooks / zendesk 2x CTE UNION ALL */
SELECT /* BENCH:C09_A8_CTE_BEFORE */
  'C09_A8_CTE_BEFORE' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(amount) AS sum_amt,
  SUM(BYTE_LENGTH(payload)) AS sum_len
FROM (
  WITH bill_join AS (
    SELECT f.event_id, f.acct_a, f.acct_b, f.amount, f.payload
    FROM sqlprove_bench.facts_part_ts f
    INNER JOIN sqlprove_bench.dims d
      ON f.dim_id = d.dim_id
    WHERE f.amount > 100
  )
  SELECT event_id, acct_a AS account_id, amount,
         'debit' AS tx_type, payload
  FROM bill_join
  UNION ALL
  SELECT event_id, acct_b AS account_id, amount,
         'credit' AS tx_type, payload
  FROM bill_join
);

SELECT /* BENCH:C09_A8_CTE_AFTER */
  'C09_A8_CTE_AFTER' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(amount) AS sum_amt,
  SUM(BYTE_LENGTH(payload)) AS sum_len
FROM (
  WITH bill_join AS (
    SELECT f.event_id, f.acct_a, f.acct_b, f.amount, f.payload
    FROM sqlprove_bench.facts_part_ts f
    INNER JOIN sqlprove_bench.dims d
      ON f.dim_id = d.dim_id
    WHERE f.amount > 100
  )
  SELECT
    event_id,
    CASE WHEN _branch = 0 THEN acct_a ELSE acct_b END AS account_id,
    amount,
    CASE WHEN _branch = 0 THEN 'debit' ELSE 'credit' END AS tx_type,
    payload
  FROM bill_join
  CROSS JOIN UNNEST([0, 1]) AS _branch
);

/* C10 (BOUNDED_VERIFIED): 4-branch disjoint UNION ALL GROUP BY */
SELECT /* BENCH:C10_A9_UNION_BEFORE */
  'C10_A9_UNION_BEFORE' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(total_amt) AS sum_amt,
  SUM(total_len) AS sum_len
FROM (
  SELECT channel, user_id,
         SUM(amount) AS total_amt,
         SUM(BYTE_LENGTH(payload)) AS total_len
  FROM sqlprove_bench.facts_part_ts
  WHERE channel = 'web'
  GROUP BY channel, user_id
  UNION ALL
  SELECT channel, user_id,
         SUM(amount) AS total_amt,
         SUM(BYTE_LENGTH(payload)) AS total_len
  FROM sqlprove_bench.facts_part_ts
  WHERE channel = 'ios'
  GROUP BY channel, user_id
  UNION ALL
  SELECT channel, user_id,
         SUM(amount) AS total_amt,
         SUM(BYTE_LENGTH(payload)) AS total_len
  FROM sqlprove_bench.facts_part_ts
  WHERE channel = 'android'
  GROUP BY channel, user_id
  UNION ALL
  SELECT channel, user_id,
         SUM(amount) AS total_amt,
         SUM(BYTE_LENGTH(payload)) AS total_len
  FROM sqlprove_bench.facts_part_ts
  WHERE channel = 'api'
  GROUP BY channel, user_id
);

SELECT /* BENCH:C10_A9_UNION_AFTER */
  'C10_A9_UNION_AFTER' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(total_amt) AS sum_amt,
  SUM(total_len) AS sum_len
FROM (
  SELECT channel, user_id,
         SUM(amount) AS total_amt,
         SUM(BYTE_LENGTH(payload)) AS total_len
  FROM sqlprove_bench.facts_part_ts
  WHERE channel IN ('web', 'ios', 'android', 'api')
  GROUP BY channel, user_id
);

/* C11 (BOUNDED_VERIFIED): 3x filtered CTE rollups -> 1-pass cond agg */
SELECT /* BENCH:C11_P1C_COND_BEFORE */
  'C11_P1C_COND_BEFORE' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(
    web_amt + COALESCE(ios_amt, 0) + COALESCE(api_amt, 0)
  ) AS sum_amt,
  SUM(web_len) AS sum_len
FROM (
  WITH web_m AS (
    SELECT user_id,
           SUM(amount) AS web_amt,
           SUM(BYTE_LENGTH(payload)) AS web_len
    FROM sqlprove_bench.facts_part_ts
    WHERE channel = 'web'
    GROUP BY user_id
  ),
  ios_m AS (
    SELECT user_id, SUM(amount) AS ios_amt
    FROM sqlprove_bench.facts_part_ts
    WHERE channel = 'ios'
    GROUP BY user_id
  ),
  api_m AS (
    SELECT user_id, SUM(amount) AS api_amt
    FROM sqlprove_bench.facts_part_ts
    WHERE channel = 'api'
    GROUP BY user_id
  )
  SELECT w.user_id, w.web_amt, w.web_len, i.ios_amt, a.api_amt
  FROM web_m w
  LEFT JOIN ios_m i ON w.user_id = i.user_id
  LEFT JOIN api_m a ON w.user_id = a.user_id
);

SELECT /* BENCH:C11_P1C_COND_AFTER */
  'C11_P1C_COND_AFTER' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(
    web_amt + COALESCE(ios_amt, 0) + COALESCE(api_amt, 0)
  ) AS sum_amt,
  SUM(web_len) AS sum_len
FROM (
  SELECT
    user_id,
    SUM(CASE WHEN channel = 'web' THEN amount END) AS web_amt,
    SUM(CASE WHEN channel = 'web' THEN BYTE_LENGTH(payload) END) AS web_len,
    SUM(CASE WHEN channel = 'ios' THEN amount END) AS ios_amt,
    SUM(CASE WHEN channel = 'api' THEN amount END) AS api_amt
  FROM sqlprove_bench.facts_part_ts
  WHERE channel IN ('web', 'ios', 'api')
  GROUP BY user_id
  HAVING COUNTIF(channel = 'web') > 0
);

/* PART 3: SIDE-BY-SIDE BIGQUERY COST & SLOT SUMMARY TABLE */
WITH raw_jobs AS (
  SELECT
    REGEXP_EXTRACT(query, r'BENCH:([A-Z0-9_]+)') AS tag,
    total_bytes_processed,
    total_bytes_billed,
    total_slot_ms,
    TIMESTAMP_DIFF(end_time, start_time, MILLISECOND) AS elapsed_ms,
    cache_hit,
    creation_time
  FROM `region-us`.INFORMATION_SCHEMA.JOBS_BY_USER
  WHERE creation_time >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 2 HOUR)
    AND job_type = 'QUERY'
    AND statement_type = 'SELECT'
    AND state = 'DONE'
    AND error_result IS NULL
    AND total_bytes_processed > 0
    AND NOT REGEXP_CONTAINS(query, r'INFORMATION_SCHEMA\.JOBS_BY_USER')
    AND REGEXP_CONTAINS(query, r'BENCH:[A-Z0-9_]+_(BEFORE|AFTER)')
),
latest AS (
  SELECT * EXCEPT (rn)
  FROM (
    SELECT
      *,
      ROW_NUMBER() OVER (
        PARTITION BY tag ORDER BY creation_time DESC
      ) AS rn
    FROM raw_jobs
  )
  WHERE rn = 1
),
paired AS (
  SELECT
    REGEXP_REPLACE(tag, r'_(BEFORE|AFTER)$', '') AS case_id,
    REGEXP_EXTRACT(tag, r'_(BEFORE|AFTER)$') AS side,
    total_bytes_processed,
    total_bytes_billed,
    total_slot_ms,
    elapsed_ms,
    cache_hit
  FROM latest
)
SELECT
  b.case_id,
  ROUND(b.total_bytes_billed / 1048576.0, 1) AS before_mb_billed,
  ROUND(a.total_bytes_billed / 1048576.0, 1) AS after_mb_billed,
  ROUND(
    100.0 * (b.total_bytes_billed - a.total_bytes_billed)
    / NULLIF(b.total_bytes_billed, 0),
    1
  ) AS billed_saved_pct,
  ROUND(b.total_bytes_processed / 1048576.0, 1) AS before_mb_proc,
  ROUND(a.total_bytes_processed / 1048576.0, 1) AS after_mb_proc,
  ROUND(
    100.0 * (b.total_bytes_processed - a.total_bytes_processed)
    / NULLIF(b.total_bytes_processed, 0),
    1
  ) AS proc_saved_pct,
  b.total_slot_ms AS before_slot_ms,
  a.total_slot_ms AS after_slot_ms,
  ROUND(
    100.0 * (b.total_slot_ms - a.total_slot_ms)
    / NULLIF(b.total_slot_ms, 0),
    1
  ) AS slot_saved_pct,
  b.elapsed_ms AS before_ms,
  a.elapsed_ms AS after_ms,
  (b.cache_hit OR a.cache_hit) AS any_cache_hit
FROM paired b
JOIN paired a
  ON b.case_id = a.case_id
 AND b.side = 'BEFORE'
 AND a.side = 'AFTER'
ORDER BY b.case_id;
