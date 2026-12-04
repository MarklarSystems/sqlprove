{{ config(materialized='table') }}

WITH active_orders AS (
    SELECT id, customer_id, amount
    FROM {{ ref('stg_orders') }}
    WHERE amount > 0
),
high_value_orders AS (
    SELECT id, customer_id, amount
    FROM {{ ref('stg_orders') }}
    WHERE amount > 100
)
SELECT DISTINCT
    a.customer_id,
    COUNT(*) AS order_count
FROM active_orders a
LEFT JOIN {{ ref('stg_customers') }} c
    ON a.customer_id = c.id
GROUP BY a.customer_id
