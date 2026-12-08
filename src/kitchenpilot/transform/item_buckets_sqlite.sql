-- raw_order_items -> item_buckets (SQLite dialect). See item_buckets.sql.
--
-- Parameters: :tenant_id, :location_id. {states} is interpolated from a
-- validated allowlist.

SELECT
    :tenant_id   AS tenant_id,
    :location_id AS location_id,
    strftime('%Y-%m-%d %H:', created_at_local)
        || printf('%02d:00', (CAST(strftime('%M', created_at_local) AS INTEGER) / 15) * 15)
        AS bucket_start,
    item_key,
    COUNT(DISTINCT order_id) AS orders_with_item,
    SUM(quantity)            AS quantity,
    SUM(gross_sales_cents)   AS revenue_cents
FROM raw_order_items
WHERE tenant_id = :tenant_id
  AND location_id = :location_id
  AND state IN ({states})
GROUP BY 1, 2, 3, 4
ORDER BY 3, 4
