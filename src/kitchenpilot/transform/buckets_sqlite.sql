-- SQLite dialect of buckets.sql. Same semantics, same column order.
--
-- Parameters: :tenant_id, :location_id, :spine_start, :spine_end
-- {states} is interpolated from a validated allowlist before execution.
--
-- Timestamps are stored as 'YYYY-MM-DD HH:MM:SS' text, which sorts and compares
-- correctly. The spine is a recursive CTE rather than a table function.

WITH RECURSIVE spine(bucket_start) AS (
    SELECT :spine_start
    UNION ALL
    SELECT datetime(bucket_start, '+15 minutes')
      FROM spine
     WHERE datetime(bucket_start, '+15 minutes') < :spine_end
),

-- Floor onto the bucket. strftime('%M') ignores seconds, so 17:29:59 floors to
-- 17:15 and 17:30:00 floors to 17:30. Integer division does the flooring.
assigned AS (
    SELECT strftime('%Y-%m-%d %H:', created_at_local)
           || printf('%02d:00', (CAST(strftime('%M', created_at_local) AS INTEGER) / 15) * 15)
           AS bucket_start,
           total_amount_cents,
           item_count
      FROM raw_orders
     WHERE tenant_id = :tenant_id
       AND location_id = :location_id
       AND state IN ({states})
),

agg AS (
    SELECT bucket_start,
           COUNT(*)                AS order_count,
           SUM(total_amount_cents) AS revenue_cents,
           SUM(item_count)         AS item_count
      FROM assigned
     GROUP BY bucket_start
),

graded AS (
    SELECT s.bucket_start,
           datetime(s.bucket_start, '+15 minutes')                      AS bucket_end,
           COALESCE(a.order_count, 0)                                   AS order_count,
           COALESCE(a.revenue_cents, 0)                                 AS revenue_cents,
           COALESCE(a.item_count, 0)                                    AS item_count,
           (CAST(strftime('%w', s.bucket_start) AS INTEGER) + 6) % 7    AS day_of_week,
           CAST(strftime('%H', s.bucket_start) AS INTEGER)              AS hour_of_day,
           CAST(strftime('%H', s.bucket_start) AS INTEGER) * 4
               + CAST(strftime('%M', s.bucket_start) AS INTEGER) / 15   AS slot_of_day,
           date(s.bucket_start)                                         AS cal_date,
           CASE
               WHEN CAST(strftime('%H', s.bucket_start) AS INTEGER) < 11 THEN 'morning'
               WHEN CAST(strftime('%H', s.bucket_start) AS INTEGER) < 14 THEN 'lunch'
               WHEN CAST(strftime('%H', s.bucket_start) AS INTEGER) < 17 THEN 'afternoon'
               WHEN CAST(strftime('%H', s.bucket_start) AS INTEGER) < 21 THEN 'dinner'
               ELSE 'late'
           END                                                          AS daypart
      FROM spine s
      LEFT JOIN agg a ON a.bucket_start = s.bucket_start
),

daily AS (
    SELECT cal_date, SUM(order_count) AS daily_orders FROM graded GROUP BY cal_date
),
daily_roll AS (
    SELECT cal_date,
           AVG(daily_orders) OVER (
               ORDER BY cal_date ROWS BETWEEN 30 PRECEDING AND 1 PRECEDING
           ) AS roll30_daily_total_avg
      FROM daily
),

rolled AS (
    SELECT g.*,
           AVG(g.order_count) OVER (
               PARTITION BY g.slot_of_day ORDER BY g.bucket_start
               ROWS BETWEEN 7 PRECEDING AND 1 PRECEDING
           ) AS roll7_same_slot_avg,
           AVG(g.order_count) OVER (
               PARTITION BY g.slot_of_day ORDER BY g.bucket_start
               ROWS BETWEEN 30 PRECEDING AND 1 PRECEDING
           ) AS roll30_same_slot_avg,
           AVG(g.order_count) OVER (
               PARTITION BY g.slot_of_day, g.day_of_week ORDER BY g.bucket_start
               ROWS BETWEEN 4 PRECEDING AND 1 PRECEDING
           ) AS roll4_same_slot_dow_avg
      FROM graded g
),

flagged AS (
    SELECT r.*,
           COALESCE(c.is_holiday, 0)         AS is_holiday,
           c.holiday_name,
           COALESCE(c.is_local_event, 0)     AS is_local_event,
           c.local_event_name,
           c.usu_phase,
           c.days_since_term_start,
           COALESCE(c.is_term_first_week, 0) AS is_term_first_week,
           d.roll30_daily_total_avg,
           CASE
               WHEN (SELECT COUNT(*) FROM business_hours
                      WHERE tenant_id = :tenant_id AND location_id = :location_id) = 0 THEN 1
               WHEN bh.open_time IS NULL OR bh.close_time IS NULL THEN 0
               WHEN bh.close_time > bh.open_time
                   THEN CASE WHEN strftime('%H:%M', r.bucket_start) >= bh.open_time
                              AND strftime('%H:%M', r.bucket_start) <  bh.close_time
                             THEN 1 ELSE 0 END
               -- close_time <= open_time means service runs past midnight
               ELSE CASE WHEN strftime('%H:%M', r.bucket_start) >= bh.open_time
                           OR strftime('%H:%M', r.bucket_start) <  bh.close_time
                         THEN 1 ELSE 0 END
           END                               AS is_open
      FROM rolled r
      LEFT JOIN daily_roll d ON d.cal_date = r.cal_date
      LEFT JOIN calendar_days c
             ON c.tenant_id = :tenant_id
            AND c.location_id = :location_id
            AND c.cal_date = r.cal_date
      LEFT JOIN business_hours bh
             ON bh.tenant_id = :tenant_id
            AND bh.location_id = :location_id
            AND bh.day_of_week = r.day_of_week
)

SELECT
    :tenant_id   AS tenant_id,
    :location_id AS location_id,
    f.bucket_start,
    f.bucket_end,
    f.order_count,
    f.revenue_cents,
    f.item_count,
    f.day_of_week,
    f.hour_of_day,
    f.slot_of_day,
    f.cal_date,
    f.daypart,
    f.is_holiday,
    f.holiday_name,
    f.is_local_event,
    f.local_event_name,
    f.usu_phase,
    f.days_since_term_start,
    f.is_term_first_week,
    f.is_open,
    f.roll7_same_slot_avg,
    f.roll30_same_slot_avg,
    f.roll4_same_slot_dow_avg,
    f.roll30_daily_total_avg,
    -- See buckets.sql for why zero-order open slots are excluded from the
    -- terciles and labelled separately.
    -- CUME_DIST, not NTILE — see buckets.sql for why ties make NTILE produce
    -- overlapping bands and an unusable thresholds table.
    CASE
        WHEN f.is_open = 0     THEN NULL
        WHEN f.order_count = 0 THEN 'idle'
        WHEN CUME_DIST() OVER (
                 PARTITION BY f.is_open, (f.order_count = 0), f.day_of_week, f.daypart
                 ORDER BY f.order_count
             ) <= 1.0 / 3.0 THEN 'low'
        WHEN CUME_DIST() OVER (
                 PARTITION BY f.is_open, (f.order_count = 0), f.day_of_week, f.daypart
                 ORDER BY f.order_count
             ) <= 2.0 / 3.0 THEN 'mid'
        ELSE 'high'
    END          AS volume_band,
    CURRENT_TIMESTAMP AS computed_at
FROM flagged f
ORDER BY f.bucket_start
