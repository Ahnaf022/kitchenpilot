-- KitchenPilot Phase 1 schema (DuckDB).
--
-- Every table is keyed by (tenant_id, location_id, ...) even though exactly one
-- tenant exists today. Adding the columns later means a migration across a
-- multi-year table plus every query rewritten; adding them now costs nothing.

CREATE TABLE IF NOT EXISTS locations (
    tenant_id        VARCHAR NOT NULL,
    location_id      VARCHAR NOT NULL,
    display_name     VARCHAR,
    timezone         VARCHAR NOT NULL,
    country          VARCHAR NOT NULL DEFAULT 'US',
    subdivision      VARCHAR,               -- e.g. 'UT'; drives the holiday calendar
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, location_id)
);

-- Weekly service hours. Feeds volume_buckets.is_open so closed-hours buckets are
-- flagged rather than deleted: the model needs a dense grid, but must not learn
-- that 3am is a permanent slump it should staff for.
CREATE TABLE IF NOT EXISTS business_hours (
    tenant_id    VARCHAR NOT NULL,
    location_id  VARCHAR NOT NULL,
    day_of_week  SMALLINT NOT NULL,          -- 0 = Monday .. 6 = Sunday
    open_time    TIME,                       -- NULL/NULL = closed all day
    close_time   TIME,                       -- < open_time means service past midnight
    PRIMARY KEY (tenant_id, location_id, day_of_week)
);

-- One row per Square order. Idempotent on (tenant_id, location_id, order_id).
CREATE TABLE IF NOT EXISTS raw_orders (
    tenant_id           VARCHAR   NOT NULL,
    location_id         VARCHAR   NOT NULL,
    order_id            VARCHAR   NOT NULL,
    created_at          TIMESTAMPTZ NOT NULL,   -- UTC, as Square reports it
    created_at_local    TIMESTAMP NOT NULL,     -- location wall clock; the bucketing key
    closed_at           TIMESTAMPTZ,            -- kept for later ticket-time features
    state               VARCHAR   NOT NULL,     -- OPEN | COMPLETED | CANCELED | DRAFT
    source_channel      VARCHAR   NOT NULL,     -- pos | kiosk | online | ...
    total_amount_cents  BIGINT    NOT NULL,     -- minor units; never a float
    currency            VARCHAR   NOT NULL DEFAULT 'USD',
    item_count          INTEGER   NOT NULL,
    version             BIGINT    NOT NULL DEFAULT 0,  -- Square's optimistic-lock version
    raw_payload         JSON,                   -- unparsed; saves a re-backfill later
    ingested_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, location_id, order_id)
);

-- Per-day calendar flags. Federal holidays, restaurant observances, local events,
-- and the USU academic phase — the strongest exogenous driver in this town.
CREATE TABLE IF NOT EXISTS calendar_days (
    tenant_id             VARCHAR NOT NULL,
    location_id           VARCHAR NOT NULL,
    cal_date              DATE    NOT NULL,
    is_holiday            BOOLEAN NOT NULL DEFAULT FALSE,
    holiday_name          VARCHAR,
    is_local_event        BOOLEAN NOT NULL DEFAULT FALSE,
    local_event_name      VARCHAR,
    usu_phase             VARCHAR,             -- in_session|finals|break|summer|closed_term
    days_since_term_start INTEGER,
    is_term_first_week    BOOLEAN NOT NULL DEFAULT FALSE,
    PRIMARY KEY (tenant_id, location_id, cal_date)
);

-- 15-minute demand grid. Dense: every slot exists, including zeros.
CREATE TABLE IF NOT EXISTS volume_buckets (
    tenant_id     VARCHAR   NOT NULL,
    location_id   VARCHAR   NOT NULL,
    bucket_start  TIMESTAMP NOT NULL,        -- local wall clock, inclusive
    bucket_end    TIMESTAMP NOT NULL,        -- local wall clock, exclusive
    order_count   INTEGER   NOT NULL,
    revenue_cents BIGINT    NOT NULL,
    item_count    INTEGER   NOT NULL,

    day_of_week   SMALLINT  NOT NULL,        -- 0 = Monday
    hour_of_day   SMALLINT  NOT NULL,
    slot_of_day   SMALLINT  NOT NULL,        -- 0..95
    cal_date      DATE      NOT NULL,
    daypart       VARCHAR   NOT NULL,        -- morning|lunch|afternoon|dinner|late

    is_holiday            BOOLEAN NOT NULL DEFAULT FALSE,
    holiday_name          VARCHAR,
    is_local_event        BOOLEAN NOT NULL DEFAULT FALSE,
    local_event_name      VARCHAR,
    usu_phase             VARCHAR,
    days_since_term_start INTEGER,
    is_term_first_week    BOOLEAN NOT NULL DEFAULT FALSE,
    is_open               BOOLEAN NOT NULL DEFAULT TRUE,

    -- All rolling columns are strictly backward-looking and EXCLUDE the current
    -- bucket. Including it would leak the label into the feature and make the
    -- Phase 2 model's MAE look far better than it is.
    roll7_same_slot_avg     DOUBLE,  -- same slot-of-day, previous 7 days
    roll30_same_slot_avg    DOUBLE,  -- same slot-of-day, previous 30 days
    roll4_same_slot_dow_avg DOUBLE,  -- same slot AND weekday, previous 4 weeks
    roll30_daily_total_avg  DOUBLE,  -- daily order total, previous 30 days (level/trend)

    -- Tercile of order_count within (day_of_week, daypart) over open buckets.
    -- DESCRIPTIVE ONLY — it is derived from this bucket's own order_count, so
    -- using it as a model input would leak the label. Its job is to condition
    -- the item-mix profile: "what gets ordered when a Friday dinner is busy".
    volume_band VARCHAR,

    computed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, location_id, bucket_start)
);

-- ---------------------------------------------------------------------
-- Item-level tables. v1 skipped item ingestion; storing raw_payload meant
-- these could be added later WITHOUT re-pulling two years from Square.
-- ---------------------------------------------------------------------

-- Menu dimension. item_key is stable across renames when Square supplies a
-- catalog_object_id; otherwise it falls back to a slug of name|variation, which
-- is stable enough for mix analysis and is the best available for ad-hoc items.
CREATE TABLE IF NOT EXISTS menu_items (
    tenant_id         VARCHAR NOT NULL,
    location_id       VARCHAR NOT NULL,
    item_key          VARCHAR NOT NULL,
    catalog_object_id VARCHAR,
    item_name         VARCHAR NOT NULL,
    variation_name    VARCHAR,
    category          VARCHAR,               -- burger|side|drink|shake|other
    first_seen_local  TIMESTAMP,
    last_seen_local   TIMESTAMP,
    orders_with_item  INTEGER NOT NULL DEFAULT 0,
    total_quantity    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant_id, location_id, item_key)
);

-- One row per order line. created_at_local and state are denormalized from the
-- order so bucketing item mix never needs a join back to raw_orders.
CREATE TABLE IF NOT EXISTS raw_order_items (
    tenant_id          VARCHAR   NOT NULL,
    location_id        VARCHAR   NOT NULL,
    order_id           VARCHAR   NOT NULL,
    line_uid           VARCHAR   NOT NULL,
    item_key           VARCHAR   NOT NULL,
    catalog_object_id  VARCHAR,
    item_name          VARCHAR   NOT NULL,
    variation_name     VARCHAR,
    category           VARCHAR,
    quantity           INTEGER   NOT NULL,
    gross_sales_cents  BIGINT    NOT NULL DEFAULT 0,
    total_money_cents  BIGINT    NOT NULL DEFAULT 0,
    created_at_local   TIMESTAMP NOT NULL,
    state              VARCHAR   NOT NULL,
    PRIMARY KEY (tenant_id, location_id, order_id, line_uid)
);

-- SPARSE by design: only (bucket, item) pairs that actually sold. Dense would be
-- ~70k buckets x ~40 items = 2.8M rows that are ~97% zeros. The volume model
-- needs a dense grid; a mix model needs observed shares.
CREATE TABLE IF NOT EXISTS item_buckets (
    tenant_id        VARCHAR   NOT NULL,
    location_id      VARCHAR   NOT NULL,
    bucket_start     TIMESTAMP NOT NULL,
    item_key         VARCHAR   NOT NULL,
    orders_with_item INTEGER   NOT NULL,
    quantity         INTEGER   NOT NULL,
    revenue_cents    BIGINT    NOT NULL,
    PRIMARY KEY (tenant_id, location_id, bucket_start, item_key)
);

-- The actual answer to "what gets ordered during a Friday dinner rush".
-- Conditioned on volume_band as well as time, because mix shifts under pressure:
-- when the line is slammed, share moves toward the fast, simple items.
CREATE TABLE IF NOT EXISTS item_mix_profile (
    tenant_id         VARCHAR NOT NULL,
    location_id       VARCHAR NOT NULL,
    day_of_week       SMALLINT NOT NULL,
    daypart           VARCHAR NOT NULL,
    volume_band       VARCHAR NOT NULL,
    item_key          VARCHAR NOT NULL,
    item_name         VARCHAR,
    category          VARCHAR,
    qty_per_order     DOUBLE,   -- expected units per order in this context
    share_of_quantity DOUBLE,   -- share of all units sold in this context
    attach_rate       DOUBLE,   -- fraction of orders containing this item
    observed_orders   INTEGER,  -- sample size behind the numbers above
    observed_quantity INTEGER,
    observed_buckets  INTEGER,
    computed_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, location_id, day_of_week, daypart, volume_band, item_key)
);

-- Maps a PREDICTED order count back onto a volume_band, so the mix profile is
-- usable at prediction time and not just in hindsight.
CREATE TABLE IF NOT EXISTS volume_band_thresholds (
    tenant_id    VARCHAR NOT NULL,
    location_id  VARCHAR NOT NULL,
    day_of_week  SMALLINT NOT NULL,
    daypart      VARCHAR NOT NULL,
    volume_band  VARCHAR NOT NULL,
    min_orders   INTEGER NOT NULL,
    max_orders   INTEGER NOT NULL,
    n_buckets    INTEGER NOT NULL,
    PRIMARY KEY (tenant_id, location_id, day_of_week, daypart, volume_band)
);

-- Backfill checkpointing. One row per (location, month window) so an interrupted
-- run resumes at the last completed window instead of restarting from scratch.
CREATE TABLE IF NOT EXISTS backfill_runs (
    tenant_id    VARCHAR   NOT NULL,
    location_id  VARCHAR   NOT NULL,
    window_start TIMESTAMPTZ NOT NULL,
    window_end   TIMESTAMPTZ NOT NULL,
    status       VARCHAR   NOT NULL,        -- running | complete | failed
    orders_seen  INTEGER   NOT NULL DEFAULT 0,
    rows_written INTEGER   NOT NULL DEFAULT 0,
    error        VARCHAR,
    started_at   TIMESTAMPTZ,
    finished_at  TIMESTAMPTZ,
    PRIMARY KEY (tenant_id, location_id, window_start)
);
