-- KitchenPilot v1 schema (Supabase / Postgres)
-- Run once:  psql "$DATABASE_URL" -f sql/001_schema.sql

create schema if not exists kp;
set search_path to kp, public;

-- ---------------------------------------------------------------------
-- 1. Raw landing zone. Append-only, never edited, never deleted.
--    Everything downstream is derived and can be rebuilt from this.
--    event_id is Square's own idempotency value, so a redelivered webhook
--    collides on the primary key and is a no-op rather than a double count.
-- ---------------------------------------------------------------------
create table if not exists square_events (
    event_id      text primary key,
    event_type    text not null,
    merchant_id   text,
    location_id   text,
    object_type   text,
    object_id     text,
    event_at      timestamptz,
    payload       jsonb not null,
    received_at   timestamptz not null default now(),
    processed_at  timestamptz
);
create index if not exists idx_square_events_unprocessed
    on square_events (received_at) where processed_at is null;
create index if not exists idx_square_events_object on square_events (object_id);

-- ---------------------------------------------------------------------
-- 2. Normalized orders. One row per order, latest version wins.
--    `version` is the out-of-order guard: Square explicitly does not
--    guarantee webhook delivery order, so a late-arriving stale update
--    must not clobber a newer one.
-- ---------------------------------------------------------------------
create table if not exists orders (
    order_id          text primary key,
    location_id       text not null,
    version           integer not null default 1,
    state             text,
    source_name       text,              -- 'Square Kiosk' | 'Square POS' | ...
    created_at        timestamptz not null,
    updated_at        timestamptz,
    closed_at         timestamptz,
    item_qty          numeric not null default 0,
    line_item_count   integer not null default 0,
    net_amount_cents  bigint not null default 0,
    ingested_at       timestamptz not null default now()
);
create index if not exists idx_orders_loc_created on orders (location_id, created_at);
create index if not exists idx_orders_source on orders (source_name);

-- ---------------------------------------------------------------------
-- 3. The time series. Gap-free: buckets with no orders exist as zeros,
--    otherwise the model never learns the dead hours and the error metrics
--    silently ignore every over-prediction into an empty window.
-- ---------------------------------------------------------------------
create table if not exists volume_buckets (
    location_id       text not null,
    bucket_start      timestamptz not null,
    bucket_minutes    integer not null default 30,
    ticket_count      integer not null default 0,
    item_qty          numeric not null default 0,
    net_amount_cents  bigint not null default 0,
    revision          integer not null default 1,
    computed_at       timestamptz not null default now(),
    primary key (location_id, bucket_start, bucket_minutes)
);
create index if not exists idx_buckets_start on volume_buckets (bucket_start);

-- ---------------------------------------------------------------------
-- 4. Prediction log. IMMUTABLE by policy and by constraint.
--    The CHECK is the whole point: a prediction whose predicted_at is not
--    strictly before the window it forecasts is not a prediction, it is a
--    lookup, and it would make the accuracy report a lie. Enforced in the
--    database so no future code path can quietly bypass it.
-- ---------------------------------------------------------------------
create table if not exists predictions (
    id               bigserial primary key,
    location_id      text not null,
    bucket_start     timestamptz not null,
    bucket_minutes   integer not null default 30,
    model_name       text not null,
    model_version    text not null,
    predicted_at     timestamptz not null,
    horizon_minutes  integer not null,
    yhat_tickets     numeric not null,
    yhat_items       numeric,
    yhat_lo          numeric,
    yhat_hi          numeric,
    is_open          boolean not null default true,
    features         jsonb,
    created_at       timestamptz not null default now(),
    constraint predictions_no_leakage check (predicted_at < bucket_start),
    constraint predictions_horizon_positive check (horizon_minutes > 0),
    unique (location_id, bucket_start, bucket_minutes, model_name, model_version, predicted_at)
);
create index if not exists idx_predictions_bucket on predictions (location_id, bucket_start);
create index if not exists idx_predictions_model on predictions (model_name, model_version);

-- Belt and braces: block UPDATE/DELETE on the prediction log outright.
create or replace function kp.reject_mutation() returns trigger as $$
begin
    raise exception 'predictions is append-only; rewriting it invalidates every accuracy number';
end;
$$ language plpgsql;

drop trigger if exists predictions_immutable on predictions;
create trigger predictions_immutable
    before update or delete on predictions
    for each row execute function kp.reject_mutation();

-- ---------------------------------------------------------------------
-- 5. Scores. Separate table so re-scoring (a bucket got revised by a late
--    webhook) never touches the prediction itself.
-- ---------------------------------------------------------------------
create table if not exists prediction_scores (
    prediction_id    bigint primary key references predictions(id) on delete cascade,
    actual_tickets   numeric not null,
    actual_items     numeric,
    abs_error        numeric not null,
    signed_error     numeric not null,
    bucket_revision  integer not null,
    scored_at        timestamptz not null default now()
);
create index if not exists idx_scores_scored_at on prediction_scores (scored_at);

-- ---------------------------------------------------------------------
-- 6. Reporting views
-- ---------------------------------------------------------------------
create or replace view scored_predictions as
select
    p.id, p.location_id, p.bucket_start, p.model_name, p.model_version,
    p.predicted_at, p.horizon_minutes, p.is_open,
    p.yhat_tickets, s.actual_tickets, s.abs_error, s.signed_error, s.scored_at,
    case
        when p.horizon_minutes <=  240 then '0-4h'
        when p.horizon_minutes <= 1440 then '4-24h'
        when p.horizon_minutes <= 4320 then '1-3d'
        else '3-7d'
    end as horizon_band
from predictions p
join prediction_scores s on s.prediction_id = p.id;

-- Weekly accuracy trend. This is the "is it getting better?" query.
-- WAPE, not MAPE: this series is full of near-zero buckets and MAPE would
-- divide by them. WAPE aggregates before dividing, so the dinner rush drives
-- the number the way it drives the kitchen.
create or replace view accuracy_weekly as
select
    location_id,
    model_name,
    model_version,
    horizon_band,
    date_trunc('week', bucket_start) as week,
    count(*)                                              as n,
    avg(abs_error)                                        as mae,
    sum(abs_error) / nullif(sum(actual_tickets), 0)       as wape,
    avg(signed_error)                                     as bias,
    avg(actual_tickets)                                   as mean_actual
from scored_predictions
where is_open
group by 1, 2, 3, 4, 5
order by week desc, model_name;
