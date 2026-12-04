/* ======================================================================
   sqlprove — Week 2 $0 Live Snowflake Free Trial Validation Benchmark
   Cost: $0 (~$0.15 of $400 free credits) | Runtime: ~2-3 min on X-SMALL
   Paste in a Snowsight SQL Worksheet and click Run -> Run All.
   ====================================================================== */

ALTER SESSION SET USE_CACHED_RESULT = FALSE;

/* PART 1: CREATE DATABASE, SCHEMA & CLUSTERED TABLES (6M rows/fact) */
CREATE DATABASE IF NOT EXISTS sqlprove_bench;
CREATE SCHEMA IF NOT EXISTS sqlprove_bench.bench;
USE SCHEMA sqlprove_bench.bench;

CREATE OR REPLACE TABLE facts_part_ts AS
WITH a AS (
  SELECT ROW_NUMBER() OVER (ORDER BY SEQ4()) - 1 AS v
  FROM TABLE(GENERATOR(ROWCOUNT => 6000))
),
b AS (
  SELECT ROW_NUMBER() OVER (ORDER BY SEQ4()) - 1 AS v
  FROM TABLE(GENERATOR(ROWCOUNT => 1000))
),
ids AS (
  SELECT a.v * 1000 + b.v + 1 AS id
  FROM a
  CROSS JOIN b
)
SELECT
  id AS event_id,
  MOD(id, 50000) + 1 AS user_id,
  MOD(id, 500000) + 1 AS dim_id,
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
  DATEADD(
    SECOND,
    FLOOR((id - 1) * 31536000 / 6000000),
    '2027-01-01 00:00:00'::TIMESTAMP_NTZ
  ) AS created_at,
  MOD(id, 1000) AS amount,
  SHA2(TO_VARCHAR(id), 512)
    || SHA2(TO_VARCHAR(id + 100000000), 512) AS payload
FROM ids
ORDER BY created_at, user_id;

CREATE OR REPLACE TABLE facts_clust_default AS
SELECT * FROM facts_part_ts
ORDER BY is_default, event_id;

CREATE OR REPLACE TABLE facts_clust_deleted AS
SELECT * FROM facts_part_ts
ORDER BY is_deleted_archive, event_id;

CREATE OR REPLACE TABLE facts_clust_dtype AS
SELECT * FROM facts_part_ts
ORDER BY dataset_type, event_id;

CREATE OR REPLACE TABLE dims AS
WITH ids AS (
  SELECT ROW_NUMBER() OVER (ORDER BY SEQ4()) AS id
  FROM TABLE(GENERATOR(ROWCOUNT => 500000))
)
SELECT
  id AS dim_id,
  'org_' || TO_VARCHAR(MOD(id, 500)) AS org_name,
  MOD(id, 10) AS region_id,
  SHA2(TO_VARCHAR(id), 512) AS dim_payload
FROM ids
ORDER BY dim_id;

CREATE OR REPLACE VIEW v_tides_feeds AS
WITH feed_days AS (
  SELECT DISTINCT
    CAST(created_at AS DATE) AS service_date,
    user_id,
    dim_id,
    payload
  FROM facts_part_ts
),
feed_meta AS (
  SELECT
    dim_id,
    MAX(region_id) AS max_reg,
    ANY_VALUE(dim_payload) AS meta_payload
  FROM dims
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

/* PART 2: 11 FORMALLY PROVEN BEFORE / AFTER PAIRS (22 QUERIES) */

/* C01 (A4 ALGEBRAICALLY_PROVEN): cal_itp_data_infra TIDES view collapse */
ALTER SESSION SET QUERY_TAG = 'BENCH:C01_A4_BEFORE';
SELECT
  'C01_A4_BEFORE' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(user_id) AS sum_amt,
  0 AS sum_len
FROM (
  SELECT DISTINCT user_id
  FROM v_tides_feeds
  WHERE user_id IS NOT NULL
);

ALTER SESSION SET QUERY_TAG = 'BENCH:C01_A4_AFTER';
SELECT
  'C01_A4_AFTER' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(user_id) AS sum_amt,
  0 AS sum_len
FROM (
  SELECT DISTINCT user_id
  FROM facts_part_ts
  WHERE user_id IS NOT NULL
);

/* C02 (A3b ALGEBRAICALLY_PROVEN): snowplow_dbt redundant DISTINCT on PK */
ALTER SESSION SET QUERY_TAG = 'BENCH:C02_A3B_BEFORE';
SELECT
  'C02_A3B_BEFORE' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(amount) AS sum_amt,
  SUM(LENGTH(payload)) AS sum_len
FROM (
  SELECT DISTINCT event_id, user_id, created_at, amount, payload
  FROM facts_part_ts
  WHERE dataset_type = 'schedule'
);

ALTER SESSION SET QUERY_TAG = 'BENCH:C02_A3B_AFTER';
SELECT
  'C02_A3B_AFTER' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(amount) AS sum_amt,
  SUM(LENGTH(payload)) AS sum_len
FROM (
  SELECT event_id, user_id, created_at, amount, payload
  FROM facts_part_ts
  WHERE dataset_type = 'schedule'
);

/* C03 (A2 ALGEBRAICALLY_PROVEN): jaffle-shop dead INNER JOIN via FK */
ALTER SESSION SET QUERY_TAG = 'BENCH:C03_A2_BEFORE';
SELECT
  'C03_A2_BEFORE' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(amount) AS sum_amt,
  SUM(LENGTH(payload)) AS sum_len
FROM (
  SELECT f.event_id, f.amount, f.payload
  FROM facts_part_ts f
  INNER JOIN dims d
    ON f.dim_id = d.dim_id
  WHERE f.dataset_type = 'rt'
);

ALTER SESSION SET QUERY_TAG = 'BENCH:C03_A2_AFTER';
SELECT
  'C03_A2_AFTER' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(amount) AS sum_amt,
  SUM(LENGTH(payload)) AS sum_len
FROM (
  SELECT f.event_id, f.amount, f.payload
  FROM facts_part_ts f
  WHERE f.dataset_type = 'rt'
);

/* C04 (A5 ALGEBRAICALLY_PROVEN): fivetran_dbt_shopify COALESCE bool */
ALTER SESSION SET QUERY_TAG = 'BENCH:C04_A5_BOOL_BEFORE';
SELECT
  'C04_A5_BOOL_BEFORE' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(amount) AS sum_amt,
  SUM(LENGTH(payload)) AS sum_len
FROM facts_clust_default
WHERE COALESCE(is_default, FALSE);

ALTER SESSION SET QUERY_TAG = 'BENCH:C04_A5_BOOL_AFTER';
SELECT
  'C04_A5_BOOL_AFTER' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(amount) AS sum_amt,
  SUM(LENGTH(payload)) AS sum_len
FROM facts_clust_default
WHERE is_default = TRUE;

/* C05 (A5 ALGEBRAICALLY_PROVEN): fivetran NOT COALESCE archive table */
ALTER SESSION SET QUERY_TAG = 'BENCH:C05_A5_DEL_BEFORE';
SELECT
  'C05_A5_DEL_BEFORE' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(amount) AS sum_amt,
  SUM(LENGTH(payload)) AS sum_len
FROM facts_clust_deleted
WHERE NOT COALESCE(is_deleted_archive, FALSE);

ALTER SESSION SET QUERY_TAG = 'BENCH:C05_A5_DEL_AFTER';
SELECT
  'C05_A5_DEL_AFTER' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(amount) AS sum_amt,
  SUM(LENGTH(payload)) AS sum_len
FROM facts_clust_deleted
WHERE (is_deleted_archive = FALSE OR is_deleted_archive IS NULL);

/* C06 (A5 ALGEBRAICALLY_PROVEN): cal_itp / shopify COALESCE <> str */
ALTER SESSION SET QUERY_TAG = 'BENCH:C06_A5_STR_BEFORE';
SELECT
  'C06_A5_STR_BEFORE' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(amount) AS sum_amt,
  SUM(LENGTH(payload)) AS sum_len
FROM facts_clust_dtype
WHERE COALESCE(dataset_type, 'schedule') <> 'schedule';

ALTER SESSION SET QUERY_TAG = 'BENCH:C06_A5_STR_AFTER';
SELECT
  'C06_A5_STR_AFTER' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(amount) AS sum_amt,
  SUM(LENGTH(payload)) AS sum_len
FROM facts_clust_dtype
WHERE dataset_type <> 'schedule';

/* C07 (A6 ALGEBRAICALLY_PROVEN): bqbooster OR -> disjoint UNION ALL */
ALTER SESSION SET QUERY_TAG = 'BENCH:C07_A6_OR_BEFORE';
SELECT
  'C07_A6_OR_BEFORE' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(amount) AS sum_amt,
  SUM(LENGTH(payload)) AS sum_len
FROM facts_part_ts
WHERE created_at >= '2027-12-15 00:00:00'::TIMESTAMP_NTZ
   OR user_id = 42;

ALTER SESSION SET QUERY_TAG = 'BENCH:C07_A6_OR_AFTER';
SELECT
  'C07_A6_OR_AFTER' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(amount) AS sum_amt,
  SUM(LENGTH(payload)) AS sum_len
FROM (
  SELECT amount, payload
  FROM facts_part_ts
  WHERE created_at >= '2027-12-15 00:00:00'::TIMESTAMP_NTZ
  UNION ALL
  SELECT amount, payload
  FROM facts_part_ts
  WHERE user_id = 42
    AND (
      created_at < '2027-12-15 00:00:00'::TIMESTAMP_NTZ
      OR created_at IS NULL
    )
);

/* C08 (A7 ALGEBRAICALLY_PROVEN): EXTRACT(YEAR/MONTH) -> range bounds */
ALTER SESSION SET QUERY_TAG = 'BENCH:C08_A7_DATE_BEFORE';
SELECT
  'C08_A7_DATE_BEFORE' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(amount) AS sum_amt,
  SUM(LENGTH(payload)) AS sum_len
FROM facts_part_ts
WHERE EXTRACT(YEAR FROM created_at) = 2027
  AND EXTRACT(MONTH FROM created_at) = 12;

ALTER SESSION SET QUERY_TAG = 'BENCH:C08_A7_DATE_AFTER';
SELECT
  'C08_A7_DATE_AFTER' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(amount) AS sum_amt,
  SUM(LENGTH(payload)) AS sum_len
FROM facts_part_ts
WHERE created_at >= '2027-12-01 00:00:00'::TIMESTAMP_NTZ
  AND created_at <  '2028-01-01 00:00:00'::TIMESTAMP_NTZ;

/* C09 (A8 ALGEBRAICALLY_PROVEN): quickbooks / zendesk 2x CTE UNION ALL */
ALTER SESSION SET QUERY_TAG = 'BENCH:C09_A8_CTE_BEFORE';
SELECT
  'C09_A8_CTE_BEFORE' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(amount) AS sum_amt,
  SUM(LENGTH(payload)) AS sum_len
FROM (
  WITH bill_join AS (
    SELECT f.event_id, f.acct_a, f.acct_b, f.amount, f.payload
    FROM facts_part_ts f
    INNER JOIN dims d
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

ALTER SESSION SET QUERY_TAG = 'BENCH:C09_A8_CTE_AFTER';
SELECT
  'C09_A8_CTE_AFTER' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(amount) AS sum_amt,
  SUM(LENGTH(payload)) AS sum_len
FROM (
  WITH bill_join AS (
    SELECT f.event_id, f.acct_a, f.acct_b, f.amount, f.payload
    FROM facts_part_ts f
    INNER JOIN dims d
      ON f.dim_id = d.dim_id
    WHERE f.amount > 100
  )
  SELECT
    event_id,
    CASE WHEN _s._branch = 0 THEN acct_a ELSE acct_b END AS account_id,
    amount,
    CASE WHEN _s._branch = 0 THEN 'debit' ELSE 'credit' END AS tx_type,
    payload
  FROM bill_join
  CROSS JOIN (SELECT column1 AS _branch FROM VALUES (0), (1)) AS _s
);

/* C10 (BOUNDED_VERIFIED): 4-branch disjoint UNION ALL GROUP BY */
ALTER SESSION SET QUERY_TAG = 'BENCH:C10_A9_UNION_BEFORE';
SELECT
  'C10_A9_UNION_BEFORE' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(total_amt) AS sum_amt,
  SUM(total_len) AS sum_len
FROM (
  SELECT channel, user_id,
         SUM(amount) AS total_amt,
         SUM(LENGTH(payload)) AS total_len
  FROM facts_part_ts
  WHERE channel = 'web'
  GROUP BY channel, user_id
  UNION ALL
  SELECT channel, user_id,
         SUM(amount) AS total_amt,
         SUM(LENGTH(payload)) AS total_len
  FROM facts_part_ts
  WHERE channel = 'ios'
  GROUP BY channel, user_id
  UNION ALL
  SELECT channel, user_id,
         SUM(amount) AS total_amt,
         SUM(LENGTH(payload)) AS total_len
  FROM facts_part_ts
  WHERE channel = 'android'
  GROUP BY channel, user_id
  UNION ALL
  SELECT channel, user_id,
         SUM(amount) AS total_amt,
         SUM(LENGTH(payload)) AS total_len
  FROM facts_part_ts
  WHERE channel = 'api'
  GROUP BY channel, user_id
);

ALTER SESSION SET QUERY_TAG = 'BENCH:C10_A9_UNION_AFTER';
SELECT
  'C10_A9_UNION_AFTER' AS case_tag,
  COUNT(*) AS row_cnt,
  SUM(total_amt) AS sum_amt,
  SUM(total_len) AS sum_len
FROM (
  SELECT channel, user_id,
         SUM(amount) AS total_amt,
         SUM(LENGTH(payload)) AS total_len
  FROM facts_part_ts
  WHERE channel IN ('web', 'ios', 'android', 'api')
  GROUP BY channel, user_id
);

/* C11 (BOUNDED_VERIFIED): 3x filtered CTE rollups -> 1-pass cond agg */
ALTER SESSION SET QUERY_TAG = 'BENCH:C11_P1C_COND_BEFORE';
SELECT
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
           SUM(LENGTH(payload)) AS web_len
    FROM facts_part_ts
    WHERE channel = 'web'
    GROUP BY user_id
  ),
  ios_m AS (
    SELECT user_id, SUM(amount) AS ios_amt
    FROM facts_part_ts
    WHERE channel = 'ios'
    GROUP BY user_id
  ),
  api_m AS (
    SELECT user_id, SUM(amount) AS api_amt
    FROM facts_part_ts
    WHERE channel = 'api'
    GROUP BY user_id
  )
  SELECT w.user_id, w.web_amt, w.web_len, i.ios_amt, a.api_amt
  FROM web_m w
  LEFT JOIN ios_m i ON w.user_id = i.user_id
  LEFT JOIN api_m a ON w.user_id = a.user_id
);

ALTER SESSION SET QUERY_TAG = 'BENCH:C11_P1C_COND_AFTER';
SELECT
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
    SUM(CASE WHEN channel = 'web' THEN LENGTH(payload) END) AS web_len,
    SUM(CASE WHEN channel = 'ios' THEN amount END) AS ios_amt,
    SUM(CASE WHEN channel = 'api' THEN amount END) AS api_amt
  FROM facts_part_ts
  WHERE channel IN ('web', 'ios', 'api')
  GROUP BY user_id
  HAVING SUM(CASE WHEN channel = 'web' THEN 1 ELSE 0 END) > 0
);

ALTER SESSION UNSET QUERY_TAG;

/* PART 3: INSTANT SIDE-BY-SIDE SNOWFLAKE PERFORMANCE TABLE */
WITH raw_q AS (
  SELECT
    SUBSTR(query_tag, 7) AS tag,
    execution_time,
    bytes_scanned,
    rows_produced,
    start_time
  FROM TABLE(
    SNOWFLAKE.INFORMATION_SCHEMA.QUERY_HISTORY_BY_SESSION(
      RESULT_LIMIT => 500
    )
  )
  WHERE query_tag LIKE 'BENCH:%'
    AND execution_status = 'SUCCESS'
    AND query_type = 'SELECT'
),
latest AS (
  SELECT
    tag,
    execution_time,
    bytes_scanned,
    rows_produced,
    ROW_NUMBER() OVER (PARTITION BY tag ORDER BY start_time DESC) AS rn
  FROM raw_q
),
paired AS (
  SELECT
    REGEXP_REPLACE(tag, '_(BEFORE|AFTER)$', '') AS case_id,
    REGEXP_SUBSTR(tag, '(BEFORE|AFTER)$') AS side,
    execution_time,
    bytes_scanned,
    rows_produced
  FROM latest
  WHERE rn = 1
)
SELECT
  b.case_id,
  ROUND(b.bytes_scanned / 1048576.0, 1) AS before_mb_scanned,
  ROUND(a.bytes_scanned / 1048576.0, 1) AS after_mb_scanned,
  ROUND(
    100.0 * (b.bytes_scanned - a.bytes_scanned)
    / NULLIF(b.bytes_scanned, 0),
    1
  ) AS bytes_saved_pct,
  b.execution_time AS before_ms,
  a.execution_time AS after_ms,
  ROUND(
    100.0 * (b.execution_time - a.execution_time)
    / NULLIF(b.execution_time, 0),
    1
  ) AS time_saved_pct
FROM paired b
JOIN paired a
  ON b.case_id = a.case_id
 AND b.side = 'BEFORE'
 AND a.side = 'AFTER'
ORDER BY b.case_id;
