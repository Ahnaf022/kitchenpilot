-- item_buckets + volume_buckets -> item_mix_profile.
--
-- One file for both engines: {p_tenant} / {p_location} are substituted with the
-- dialect's parameter marker ($name for DuckDB, :name for SQLite) before
-- execution. Everything else here is plain SQL both understand.
--
-- The question this answers: "on a Friday dinner that is running BUSY, what
-- comes out of the kitchen?" Conditioning on volume_band as well as day and
-- daypart is the whole point — mix shifts under pressure. When the line is
-- slammed, share moves toward the fast, simple items and away from the fussy
-- ones. A profile keyed only on time would average that effect away.
--
-- `* 1.0` is not decoration: SQLite does integer division without it.

WITH ctx AS (
    -- Open buckets only; volume_band is NULL outside service hours.
    SELECT bucket_start, day_of_week, daypart, volume_band, order_count
    FROM volume_buckets
    WHERE tenant_id = {p_tenant}
      AND location_id = {p_location}
      AND volume_band IS NOT NULL
),

ctx_totals AS (
    SELECT day_of_week, daypart, volume_band,
           SUM(order_count) AS ctx_orders,
           COUNT(*)         AS ctx_buckets
    FROM ctx
    GROUP BY 1, 2, 3
),

item_ctx AS (
    SELECT c.day_of_week,
           c.daypart,
           c.volume_band,
           ib.item_key,
           SUM(ib.quantity)         AS observed_quantity,
           SUM(ib.orders_with_item) AS orders_with_item,
           COUNT(*)                 AS observed_buckets
    FROM item_buckets ib
    JOIN ctx c ON c.bucket_start = ib.bucket_start
    WHERE ib.tenant_id = {p_tenant}
      AND ib.location_id = {p_location}
    GROUP BY 1, 2, 3, 4
),

ctx_qty AS (
    SELECT day_of_week, daypart, volume_band, SUM(observed_quantity) AS total_qty
    FROM item_ctx
    GROUP BY 1, 2, 3
)

SELECT
    {p_tenant}   AS tenant_id,
    {p_location} AS location_id,
    i.day_of_week,
    i.daypart,
    i.volume_band,
    i.item_key,
    m.item_name,
    m.category,
    -- Expected units of this item per ORDER in this context. Multiply by a
    -- predicted order count to get a prep quantity.
    i.observed_quantity * 1.0 / NULLIF(t.ctx_orders, 0) AS qty_per_order,
    -- Share of all units sold in this context. Sums to 1.0 across items.
    i.observed_quantity * 1.0 / NULLIF(q.total_qty, 0)  AS share_of_quantity,
    -- Fraction of orders containing this item at least once.
    i.orders_with_item  * 1.0 / NULLIF(t.ctx_orders, 0) AS attach_rate,
    t.ctx_orders        AS observed_orders,
    i.observed_quantity AS observed_quantity,
    i.observed_buckets  AS observed_buckets,
    CURRENT_TIMESTAMP   AS computed_at
FROM item_ctx i
JOIN ctx_totals t
      ON t.day_of_week = i.day_of_week
     AND t.daypart     = i.daypart
     AND t.volume_band = i.volume_band
JOIN ctx_qty q
      ON q.day_of_week = i.day_of_week
     AND q.daypart     = i.daypart
     AND q.volume_band = i.volume_band
LEFT JOIN menu_items m
      ON m.tenant_id   = {p_tenant}
     AND m.location_id = {p_location}
     AND m.item_key    = i.item_key
ORDER BY i.day_of_week, i.daypart, i.volume_band, share_of_quantity DESC
