-- raw_order_items -> item_buckets (DuckDB dialect).
--
-- Parameters: $tenant_id, $location_id. {states} is interpolated from a
-- validated allowlist.
--
-- SPARSE by design: only (bucket, item) pairs that actually sold. Dense would be
-- ~70k buckets x ~20 items of which ~97% are zeros. The volume model needs a
-- dense grid; a mix model needs observed shares.

SELECT
    $tenant_id   AS tenant_id,
    $location_id AS location_id,
    date_trunc('hour', created_at_local)
        + to_minutes(CAST(floor(extract('minute' FROM created_at_local) / 15) * 15 AS INTEGER))
        AS bucket_start,
    item_key,
    COUNT(DISTINCT order_id) AS orders_with_item,
    SUM(quantity)            AS quantity,
    SUM(gross_sales_cents)   AS revenue_cents
FROM raw_order_items
WHERE tenant_id = $tenant_id
  AND location_id = $location_id
  AND state IN ({states})
GROUP BY 1, 2, 3, 4
ORDER BY 3, 4
