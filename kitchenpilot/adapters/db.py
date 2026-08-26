"""Postgres/Supabase repository. Thin on purpose.

All modeling logic lives in ``kitchenpilot.core`` and operates on DataFrames,
so it is unit-testable with no database at all. This module only moves rows.
"""
from __future__ import annotations

import json
import logging
from contextlib import contextmanager

import pandas as pd
import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from ..config import SETTINGS

log = logging.getLogger(__name__)
_pool: ConnectionPool | None = None


def pool() -> ConnectionPool:
    global _pool
    if _pool is None:
        if not SETTINGS.database_url:
            raise RuntimeError("DATABASE_URL is not set")
        _pool = ConnectionPool(SETTINGS.database_url, min_size=1, max_size=8, open=True)
    return _pool


@contextmanager
def conn():
    with pool().connection() as c:
        c.execute("set search_path to kp, public")
        yield c


# -- raw events -------------------------------------------------------------
def insert_raw_event(evt: dict, payload: dict) -> bool:
    """Land a webhook event. Returns False if it was a redelivery (already seen).

    Square resends for up to 24h and does not promise exactly-once, so this is
    the single choke point where duplicates die.
    """
    with conn() as c:
        cur = c.execute(
            """
            insert into square_events
                (event_id, event_type, merchant_id, location_id,
                 object_type, object_id, event_at, payload)
            values (%s, %s, %s, %s, %s, %s, %s, %s)
            on conflict (event_id) do nothing
            """,
            (
                evt["event_id"], evt["event_type"], evt.get("merchant_id"),
                evt.get("location_id"), evt.get("object_type"), evt.get("object_id"),
                evt.get("created_at"), json.dumps(payload),
            ),
        )
        return cur.rowcount > 0


def mark_processed(event_id: str) -> None:
    with conn() as c:
        c.execute("update square_events set processed_at = now() where event_id = %s", (event_id,))


def unprocessed_events(limit: int = 500) -> list[dict]:
    with conn() as c:
        cur = c.cursor(row_factory=dict_row)
        cur.execute(
            "select * from square_events where processed_at is null "
            "order by received_at limit %s",
            (limit,),
        )
        return cur.fetchall()


# -- orders -----------------------------------------------------------------
UPSERT_ORDER = """
insert into orders (order_id, location_id, version, state, source_name,
                    created_at, updated_at, closed_at,
                    item_qty, line_item_count, net_amount_cents)
values (%(order_id)s, %(location_id)s, %(version)s, %(state)s, %(source_name)s,
        %(created_at)s, %(updated_at)s, %(closed_at)s,
        %(item_qty)s, %(line_item_count)s, %(net_amount_cents)s)
on conflict (order_id) do update set
    location_id      = excluded.location_id,
    version          = excluded.version,
    state            = excluded.state,
    source_name      = excluded.source_name,
    created_at       = excluded.created_at,
    updated_at       = excluded.updated_at,
    closed_at        = excluded.closed_at,
    item_qty         = excluded.item_qty,
    line_item_count  = excluded.line_item_count,
    net_amount_cents = excluded.net_amount_cents,
    ingested_at      = now()
-- The out-of-order guard. Square does not guarantee webhook ordering, so a
-- stale order.updated arriving after a newer one must be dropped, not applied.
where orders.version <= excluded.version
"""


def upsert_orders(rows: pd.DataFrame) -> int:
    if rows.empty:
        return 0
    records = rows.where(pd.notna(rows), None).to_dict("records")
    with conn() as c:
        with c.cursor() as cur:
            cur.executemany(UPSERT_ORDER, records)
    return len(records)


# -- buckets ----------------------------------------------------------------
REBUILD_BUCKETS = """
with grid as (
    select generate_series(
        date_trunc('hour', %(start)s::timestamptz),
        %(end)s::timestamptz,
        make_interval(mins => %(mins)s)
    ) as bucket_start
),
agg as (
    select
        date_trunc('hour', created_at)
            + make_interval(mins => (extract(minute from created_at)::int / %(mins)s) * %(mins)s)
            as bucket_start,
        count(*)                        as ticket_count,
        coalesce(sum(item_qty), 0)      as item_qty,
        coalesce(sum(net_amount_cents), 0) as net_amount_cents
    from orders
    where location_id = %(loc)s
      and created_at >= %(start)s and created_at < %(end)s
      and state in ('COMPLETED', 'OPEN')
    group by 1
)
insert into volume_buckets
    (location_id, bucket_start, bucket_minutes, ticket_count, item_qty,
     net_amount_cents, revision, computed_at)
select %(loc)s, g.bucket_start, %(mins)s,
       coalesce(a.ticket_count, 0), coalesce(a.item_qty, 0),
       coalesce(a.net_amount_cents, 0), 1, now()
from grid g left join agg a using (bucket_start)
on conflict (location_id, bucket_start, bucket_minutes) do update set
    ticket_count     = excluded.ticket_count,
    item_qty         = excluded.item_qty,
    net_amount_cents = excluded.net_amount_cents,
    revision         = volume_buckets.revision + 1,
    computed_at      = now()
where volume_buckets.ticket_count is distinct from excluded.ticket_count
   or volume_buckets.item_qty is distinct from excluded.item_qty
"""


def rebuild_buckets(location_id: str, start, end, minutes: int | None = None) -> None:
    """Recompute the time series for a window. Idempotent; bumps `revision`
    only when a value actually changed, so re-scoring can be targeted."""
    mins = minutes or SETTINGS.bucket_minutes
    with conn() as c:
        c.execute(REBUILD_BUCKETS, {"loc": location_id, "start": start, "end": end, "mins": mins})


def load_buckets(location_id: str, start=None, end=None, minutes: int | None = None) -> pd.DataFrame:
    mins = minutes or SETTINGS.bucket_minutes
    sql = ("select location_id, bucket_start, ticket_count, item_qty, net_amount_cents "
           "from volume_buckets where location_id = %s and bucket_minutes = %s")
    params: list = [location_id, mins]
    if start is not None:
        sql += " and bucket_start >= %s"; params.append(start)
    if end is not None:
        sql += " and bucket_start < %s"; params.append(end)
    sql += " order by bucket_start"
    with conn() as c:
        df = _fetch_df(c, sql, params)
    if not df.empty:
        df["bucket_start"] = pd.to_datetime(df["bucket_start"], utc=True).dt.tz_convert(
            SETTINGS.timezone
        )
    return df


def _fetch_df(c: psycopg.Connection, sql: str, params: list) -> pd.DataFrame:
    cur = c.cursor(row_factory=dict_row)
    cur.execute(sql, params)
    return pd.DataFrame(cur.fetchall())


# -- predictions ------------------------------------------------------------
def write_predictions(df: pd.DataFrame) -> int:
    """Append to the prediction log. The DB CHECK rejects any row whose
    predicted_at is not strictly before its bucket -- that is the leakage
    guard, and it is meant to fail loudly rather than be handled."""
    if df.empty:
        return 0
    cols = ["location_id", "bucket_start", "bucket_minutes", "model_name", "model_version",
            "predicted_at", "horizon_minutes", "yhat_tickets", "yhat_items",
            "yhat_lo", "yhat_hi", "is_open"]
    records = df[cols].where(pd.notna(df[cols]), None).to_dict("records")
    sql = f"""
        insert into predictions ({', '.join(cols)})
        values ({', '.join('%(' + c + ')s' for c in cols)})
        on conflict do nothing
    """
    with conn() as c:
        with c.cursor() as cur:
            cur.executemany(sql, records)
    return len(records)


SCORE_PENDING = """
insert into prediction_scores
    (prediction_id, actual_tickets, actual_items, abs_error, signed_error, bucket_revision)
select p.id, b.ticket_count, b.item_qty,
       abs(p.yhat_tickets - b.ticket_count),
       p.yhat_tickets - b.ticket_count,
       b.revision
from predictions p
join volume_buckets b
  on b.location_id = p.location_id
 and b.bucket_start = p.bucket_start
 and b.bucket_minutes = p.bucket_minutes
left join prediction_scores s on s.prediction_id = p.id
where p.location_id = %(loc)s
  -- only score windows that have actually closed
  and p.bucket_start + make_interval(mins => p.bucket_minutes) <= now()
  and (s.prediction_id is null or s.bucket_revision < b.revision)
on conflict (prediction_id) do update set
    actual_tickets  = excluded.actual_tickets,
    actual_items    = excluded.actual_items,
    abs_error       = excluded.abs_error,
    signed_error    = excluded.signed_error,
    bucket_revision = excluded.bucket_revision,
    scored_at       = now()
"""


def score_pending(location_id: str) -> int:
    """Close the feedback loop: every prediction whose window has ended gets
    compared to the actual, and re-compared if a late webhook revised it."""
    with conn() as c:
        cur = c.execute(SCORE_PENDING, {"loc": location_id})
        return cur.rowcount


def accuracy_weekly(location_id: str, weeks: int = 12) -> pd.DataFrame:
    sql = ("select * from accuracy_weekly where location_id = %s "
           "and week >= now() - make_interval(weeks => %s) order by week")
    with conn() as c:
        return _fetch_df(c, sql, [location_id, weeks])
