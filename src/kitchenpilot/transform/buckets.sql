-- Rebuild volume_buckets for one (tenant_id, location_id). DuckDB dialect.
--
-- Parameters: $tenant_id, $location_id, $spine_start, $spine_end
-- {states} is interpolated from a validated allowlist before execution.
--
-- Key decisions encoded here:
--   * Buckets are half-open [bucket_start, bucket_start + 15m) in LOCAL time.
--   * The spine is dense. Zero-order slots get a row, because a model that
--     never sees a lull cannot predict one.
--   * Closed hours are flagged via is_open, never deleted — the grid stays
--     regular so the window functions below stay exact.
--   * Every rolling column excludes the current bucket (ROWS ... 1 PRECEDING).
--     Including it leaks the label into the feature.
--   * volume_band is computed LAST, from this bucket's own order_count. It is a
--     descriptive conditioning key for the item-mix profile, never a model input.

WITH spine AS (
    SELECT r AS bucket_start
    FROM range($spine_start::TIMESTAMP, $spine_end::TIMESTAMP, INTERVAL 15 MINUTE) t(r)
),

-- Floor each order onto its bucket. extract(minute) ignores seconds, so an
-- order at 17:29:59.999 floors to 17:15 and 17:30:00.000 floors to 17:30.
assigned AS (
    SELECT
        date_trunc('hour', created_at_local)
            + to_minutes(CAST(floor(extract('minute' FROM created_at_local) / 15) * 15 AS INTEGER))
            AS bucket_start,
        total_amount_cents,
        item_count
    FROM raw_orders
    WHERE tenant_id = $tenant_id
      AND location_id = $location_id
      AND state IN ({states})
),

agg AS (
    SELECT
        bucket_start,
        COUNT(*)                        AS order_count,
        SUM(total_amount_cents)         AS revenue_cents,
        SUM(item_count)                 AS item_count
    FROM assigned
    GROUP BY bucket_start
),

graded AS (
    SELECT
        s.bucket_start,
        s.bucket_start + INTERVAL 15 MINUTE                              AS bucket_end,
        COALESCE(a.order_count, 0)                                       AS order_count,
        COALESCE(a.revenue_cents, 0)                                     AS revenue_cents,
        COALESCE(a.item_count, 0)                                        AS item_count,
        CAST(extract('isodow' FROM s.bucket_start) - 1 AS SMALLINT)      AS day_of_week,
        CAST(extract('hour' FROM s.bucket_start) AS SMALLINT)            AS hour_of_day,
        CAST(extract('hour' FROM s.bucket_start) * 4
             + floor(extract('minute' FROM s.bucket_start) / 15) AS SMALLINT) AS slot_of_day,
        CAST(s.bucket_start AS DATE)                                     AS cal_date,
        CASE
            WHEN extract('hour' FROM s.bucket_start) < 11 THEN 'morning'
            WHEN extract('hour' FROM s.bucket_start) < 14 THEN 'lunch'
            WHEN extract('hour' FROM s.bucket_start) < 17 THEN 'afternoon'
            WHEN extract('hour' FROM s.bucket_start) < 21 THEN 'dinner'
            ELSE 'late'
        END                                                              AS daypart
    FROM spine s
    LEFT JOIN agg a USING (bucket_start)
),

-- Daily level/trend term: mean daily order total over the previous 30 days.
daily AS (
    SELECT cal_date, SUM(order_count) AS daily_orders
    FROM graded
    GROUP BY cal_date
),
daily_roll AS (
    SELECT
        cal_date,
        AVG(daily_orders) OVER (
            ORDER BY cal_date
            ROWS BETWEEN 30 PRECEDING AND 1 PRECEDING
        ) AS roll30_daily_total_avg
    FROM daily
),

rolled AS (
    SELECT
        g.*,
        AVG(g.order_count) OVER (
            PARTITION BY g.slot_of_day
            ORDER BY g.bucket_start
            ROWS BETWEEN 7 PRECEDING AND 1 PRECEDING
        ) AS roll7_same_slot_avg,
        AVG(g.order_count) OVER (
            PARTITION BY g.slot_of_day
            ORDER BY g.bucket_start
            ROWS BETWEEN 30 PRECEDING AND 1 PRECEDING
        ) AS roll30_same_slot_avg,
        AVG(g.order_count) OVER (
            PARTITION BY g.slot_of_day, g.day_of_week
            ORDER BY g.bucket_start
            ROWS BETWEEN 4 PRECEDING AND 1 PRECEDING
        ) AS roll4_same_slot_dow_avg
    FROM graded g
),

-- is_open: if the location has no business_hours rows at all, assume open
-- rather than silently flagging two years of data as closed.
hours_defined AS (
    SELECT COUNT(*) > 0 AS has_hours
    FROM business_hours
    WHERE tenant_id = $tenant_id AND location_id = $location_id
),

flagged AS (
    SELECT
        r.*,
        COALESCE(c.is_holiday, FALSE)         AS is_holiday,
        c.holiday_name,
        COALESCE(c.is_local_event, FALSE)     AS is_local_event,
        c.local_event_name,
        c.usu_phase,
        c.days_since_term_start,
        COALESCE(c.is_term_first_week, FALSE) AS is_term_first_week,
        d.roll30_daily_total_avg,
        CASE
            WHEN NOT h.has_hours THEN TRUE
            WHEN bh.open_time IS NULL OR bh.close_time IS NULL THEN FALSE
            WHEN bh.close_time > bh.open_time
                THEN CAST(r.bucket_start AS TIME) >= bh.open_time
                     AND CAST(r.bucket_start AS TIME) < bh.close_time
            -- close_time <= open_time means service runs past midnight
            ELSE CAST(r.bucket_start AS TIME) >= bh.open_time
                 OR CAST(r.bucket_start AS TIME) < bh.close_time
        END                                   AS is_open
    FROM rolled r
    CROSS JOIN hours_defined h
    LEFT JOIN daily_roll d ON d.cal_date = r.cal_date
    LEFT JOIN calendar_days c
           ON c.tenant_id = $tenant_id
          AND c.location_id = $location_id
          AND c.cal_date = r.cal_date
    LEFT JOIN business_hours bh
           ON bh.tenant_id = $tenant_id
          AND bh.location_id = $location_id
          AND bh.day_of_week = r.day_of_week
)

SELECT
    $tenant_id   AS tenant_id,
    $location_id AS location_id,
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
    -- Terciles are taken over open buckets that actually sold something.
    -- Including the zero buckets would collapse the bands: on a grid where most
    -- open slots are empty, 'low' and 'mid' fill with zeros and every real rush
    -- lands in 'high', which makes conditioning on the band meaningless. Empty
    -- open slots get their own label instead.
    -- CUME_DIST, not NTILE: order counts are small integers with heavy ties, and
    -- NTILE splits a tie across bands to keep group sizes equal. That produced
    -- overlapping bands (a 1-order bucket landing in 'high') and made the
    -- thresholds table useless for mapping a PREDICTED count onto a band.
    -- CUME_DIST gives every tied value the same rank, so bands are contiguous
    -- ranges — uneven in size, which is the honest result for discrete counts.
    CASE
        WHEN NOT f.is_open      THEN NULL
        WHEN f.order_count = 0  THEN 'idle'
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
    now()        AS computed_at
FROM flagged f
ORDER BY f.bucket_start
