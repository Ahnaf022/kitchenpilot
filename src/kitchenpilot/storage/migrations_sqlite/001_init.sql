-- SQLite mirror of the DuckDB schema. Same tables, same keys, same column order.
-- Timestamps are 'YYYY-MM-DD HH:MM:SS' text (lexicographically sortable).

CREATE TABLE IF NOT EXISTS locations (
    tenant_id    TEXT NOT NULL,
    location_id  TEXT NOT NULL,
    display_name TEXT,
    timezone     TEXT NOT NULL,
    country      TEXT NOT NULL DEFAULT 'US',
    subdivision  TEXT,
    created_at   TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (tenant_id, location_id)
);

CREATE TABLE IF NOT EXISTS business_hours (
    tenant_id   TEXT    NOT NULL,
    location_id TEXT    NOT NULL,
    day_of_week INTEGER NOT NULL,   -- 0 = Monday .. 6 = Sunday
    open_time   TEXT,               -- 'HH:MM'; NULL/NULL = closed all day
    close_time  TEXT,               -- < open_time means service past midnight
    PRIMARY KEY (tenant_id, location_id, day_of_week)
);

CREATE TABLE IF NOT EXISTS raw_orders (
    tenant_id          TEXT    NOT NULL,
    location_id        TEXT    NOT NULL,
    order_id           TEXT    NOT NULL,
    created_at         TEXT    NOT NULL,   -- UTC
    created_at_local   TEXT    NOT NULL,   -- location wall clock; bucketing key
    closed_at          TEXT,
    state              TEXT    NOT NULL,
    source_channel     TEXT    NOT NULL,
    total_amount_cents INTEGER NOT NULL,
    currency           TEXT    NOT NULL DEFAULT 'USD',
    item_count         INTEGER NOT NULL,
    version            INTEGER NOT NULL DEFAULT 0,
    raw_payload        TEXT,
    ingested_at        TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at         TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (tenant_id, location_id, order_id)
);

CREATE INDEX IF NOT EXISTS idx_raw_orders_local
    ON raw_orders (tenant_id, location_id, created_at_local);

CREATE TABLE IF NOT EXISTS calendar_days (
    tenant_id             TEXT    NOT NULL,
    location_id           TEXT    NOT NULL,
    cal_date              TEXT    NOT NULL,
    is_holiday            INTEGER NOT NULL DEFAULT 0,
    holiday_name          TEXT,
    is_local_event        INTEGER NOT NULL DEFAULT 0,
    local_event_name      TEXT,
    usu_phase             TEXT,
    days_since_term_start INTEGER,
    is_term_first_week    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant_id, location_id, cal_date)
);

CREATE TABLE IF NOT EXISTS volume_buckets (
    tenant_id     TEXT    NOT NULL,
    location_id   TEXT    NOT NULL,
    bucket_start  TEXT    NOT NULL,
    bucket_end    TEXT    NOT NULL,
    order_count   INTEGER NOT NULL,
    revenue_cents INTEGER NOT NULL,
    item_count    INTEGER NOT NULL,

    day_of_week   INTEGER NOT NULL,
    hour_of_day   INTEGER NOT NULL,
    slot_of_day   INTEGER NOT NULL,
    cal_date      TEXT    NOT NULL,
    daypart       TEXT    NOT NULL,

    is_holiday            INTEGER NOT NULL DEFAULT 0,
    holiday_name          TEXT,
    is_local_event        INTEGER NOT NULL DEFAULT 0,
    local_event_name      TEXT,
    usu_phase             TEXT,
    days_since_term_start INTEGER,
    is_term_first_week    INTEGER NOT NULL DEFAULT 0,
    is_open               INTEGER NOT NULL DEFAULT 1,

    roll7_same_slot_avg     REAL,
    roll30_same_slot_avg    REAL,
    roll4_same_slot_dow_avg REAL,
    roll30_daily_total_avg  REAL,

    -- Descriptive only; derived from this bucket's own order_count. See the
    -- DuckDB migration for why it must never be used as a model input.
    volume_band TEXT,

    computed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (tenant_id, location_id, bucket_start)
);

CREATE TABLE IF NOT EXISTS menu_items (
    tenant_id         TEXT    NOT NULL,
    location_id       TEXT    NOT NULL,
    item_key          TEXT    NOT NULL,
    catalog_object_id TEXT,
    item_name         TEXT    NOT NULL,
    variation_name    TEXT,
    category          TEXT,
    first_seen_local  TEXT,
    last_seen_local   TEXT,
    orders_with_item  INTEGER NOT NULL DEFAULT 0,
    total_quantity    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant_id, location_id, item_key)
);

CREATE TABLE IF NOT EXISTS raw_order_items (
    tenant_id         TEXT    NOT NULL,
    location_id       TEXT    NOT NULL,
    order_id          TEXT    NOT NULL,
    line_uid          TEXT    NOT NULL,
    item_key          TEXT    NOT NULL,
    catalog_object_id TEXT,
    item_name         TEXT    NOT NULL,
    variation_name    TEXT,
    category          TEXT,
    quantity          INTEGER NOT NULL,
    gross_sales_cents INTEGER NOT NULL DEFAULT 0,
    total_money_cents INTEGER NOT NULL DEFAULT 0,
    created_at_local  TEXT    NOT NULL,
    state             TEXT    NOT NULL,
    PRIMARY KEY (tenant_id, location_id, order_id, line_uid)
);

CREATE INDEX IF NOT EXISTS idx_raw_order_items_local
    ON raw_order_items (tenant_id, location_id, created_at_local);

CREATE TABLE IF NOT EXISTS item_buckets (
    tenant_id        TEXT    NOT NULL,
    location_id      TEXT    NOT NULL,
    bucket_start     TEXT    NOT NULL,
    item_key         TEXT    NOT NULL,
    orders_with_item INTEGER NOT NULL,
    quantity         INTEGER NOT NULL,
    revenue_cents    INTEGER NOT NULL,
    PRIMARY KEY (tenant_id, location_id, bucket_start, item_key)
);

CREATE TABLE IF NOT EXISTS item_mix_profile (
    tenant_id         TEXT    NOT NULL,
    location_id       TEXT    NOT NULL,
    day_of_week       INTEGER NOT NULL,
    daypart           TEXT    NOT NULL,
    volume_band       TEXT    NOT NULL,
    item_key          TEXT    NOT NULL,
    item_name         TEXT,
    category          TEXT,
    qty_per_order     REAL,
    share_of_quantity REAL,
    attach_rate       REAL,
    observed_orders   INTEGER,
    observed_quantity INTEGER,
    observed_buckets  INTEGER,
    computed_at       TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (tenant_id, location_id, day_of_week, daypart, volume_band, item_key)
);

CREATE TABLE IF NOT EXISTS volume_band_thresholds (
    tenant_id   TEXT    NOT NULL,
    location_id TEXT    NOT NULL,
    day_of_week INTEGER NOT NULL,
    daypart     TEXT    NOT NULL,
    volume_band TEXT    NOT NULL,
    min_orders  INTEGER NOT NULL,
    max_orders  INTEGER NOT NULL,
    n_buckets   INTEGER NOT NULL,
    PRIMARY KEY (tenant_id, location_id, day_of_week, daypart, volume_band)
);

CREATE TABLE IF NOT EXISTS backfill_runs (
    tenant_id    TEXT    NOT NULL,
    location_id  TEXT    NOT NULL,
    window_start TEXT    NOT NULL,
    window_end   TEXT    NOT NULL,
    status       TEXT    NOT NULL,
    orders_seen  INTEGER NOT NULL DEFAULT 0,
    rows_written INTEGER NOT NULL DEFAULT 0,
    error        TEXT,
    started_at   TEXT,
    finished_at  TEXT,
    PRIMARY KEY (tenant_id, location_id, window_start)
);
