"""SQLite implementation of `OrderStore`.

Two jobs:

1. It is the proof that `OrderStore` is a real seam. A second backend dropping
   in without touching ingestion or transform code is the same property that
   makes the eventual Postgres swap a swap rather than a rewrite — and it is
   worth demonstrating before betting a phase on the claim.
2. It runs anywhere Python does, with no wheels to install, so the pipeline and
   its tests are verifiable in environments where DuckDB is unavailable.

DuckDB remains the default backend. This one is not tuned for two years of
analytics scans.
"""

from __future__ import annotations

import logging
import sqlite3
import statistics
from collections.abc import Iterable, Sequence
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from kitchenpilot.square.orders import NormalizedOrder
from kitchenpilot.storage.base import OrderStore, validated_states as _validated_states

log = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).parent / "migrations_sqlite"
TRANSFORM_DIR = Path(__file__).parent.parent / "transform"
BUCKETS_SQL = TRANSFORM_DIR / "buckets_sqlite.sql"
ITEM_BUCKETS_SQL = TRANSFORM_DIR / "item_buckets_sqlite.sql"
ITEM_MIX_SQL = TRANSFORM_DIR / "item_mix.sql"
TS_FORMAT = "%Y-%m-%d %H:%M:%S"

_RAW_ORDER_COLUMNS = (
    "tenant_id", "location_id", "order_id", "created_at", "created_at_local",
    "closed_at", "state", "source_channel", "total_amount_cents", "currency",
    "item_count", "version", "raw_payload",
)

_BUCKET_COLUMNS = (
    "tenant_id", "location_id", "bucket_start", "bucket_end", "order_count",
    "revenue_cents", "item_count", "day_of_week", "hour_of_day", "slot_of_day",
    "cal_date", "daypart", "is_holiday", "holiday_name", "is_local_event",
    "local_event_name", "usu_phase", "days_since_term_start", "is_term_first_week",
    "is_open", "roll7_same_slot_avg", "roll30_same_slot_avg",
    "roll4_same_slot_dow_avg", "roll30_daily_total_avg", "volume_band", "computed_at",
)

_CALENDAR_COLUMNS = (
    "tenant_id", "location_id", "cal_date", "is_holiday", "holiday_name",
    "is_local_event", "local_event_name", "usu_phase", "days_since_term_start",
    "is_term_first_week",
)

_ITEM_COLUMNS = (
    "tenant_id", "location_id", "order_id", "line_uid", "item_key",
    "catalog_object_id", "item_name", "variation_name", "category", "quantity",
    "gross_sales_cents", "total_money_cents", "created_at_local", "state",
)

_ITEM_BUCKET_COLUMNS = (
    "tenant_id", "location_id", "bucket_start", "item_key", "orders_with_item",
    "quantity", "revenue_cents",
)

_MIX_COLUMNS = (
    "tenant_id", "location_id", "day_of_week", "daypart", "volume_band", "item_key",
    "item_name", "category", "qty_per_order", "share_of_quantity", "attach_rate",
    "observed_orders", "observed_quantity", "observed_buckets", "computed_at",
)


def _fmt(value: datetime | None, *, to_utc: bool = False) -> str | None:
    if value is None:
        return None
    if to_utc and value.tzinfo is not None:
        from datetime import UTC

        value = value.astimezone(UTC)
    return value.strftime(TS_FORMAT)


class SQLiteOrderStore(OrderStore):
    """SQLite-backed store. Pass ':memory:' for tests."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self.con = sqlite3.connect(self.db_path)
        self.con.execute("PRAGMA journal_mode = WAL")
        self.con.execute("PRAGMA synchronous = NORMAL")

    # --- schema -----------------------------------------------------------

    def migrate(self) -> None:
        for script in sorted(MIGRATIONS_DIR.glob("*.sql")):
            self.con.executescript(script.read_text())
        self.con.commit()

    def close(self) -> None:
        self.con.close()

    def __enter__(self) -> SQLiteOrderStore:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # --- reference data ---------------------------------------------------

    def upsert_location(
        self,
        *,
        tenant_id: str,
        location_id: str,
        timezone: str,
        display_name: str | None = None,
        country: str = "US",
        subdivision: str | None = None,
    ) -> None:
        self.con.execute(
            """
            INSERT INTO locations
                (tenant_id, location_id, display_name, timezone, country, subdivision)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (tenant_id, location_id) DO UPDATE SET
                display_name = excluded.display_name,
                timezone     = excluded.timezone,
                country      = excluded.country,
                subdivision  = excluded.subdivision
            """,
            (tenant_id, location_id, display_name, timezone, country, subdivision),
        )
        self.con.commit()

    def set_business_hours(
        self,
        *,
        tenant_id: str,
        location_id: str,
        hours: Sequence[tuple[int, str | None, str | None]],
    ) -> None:
        self.con.execute(
            "DELETE FROM business_hours WHERE tenant_id = ? AND location_id = ?",
            (tenant_id, location_id),
        )
        if hours:
            self.con.executemany(
                """
                INSERT INTO business_hours
                    (tenant_id, location_id, day_of_week, open_time, close_time)
                VALUES (?, ?, ?, ?, ?)
                """,
                [(tenant_id, location_id, dow, o, c) for dow, o, c in hours],
            )
        self.con.commit()

    def upsert_calendar_days(
        self,
        *,
        tenant_id: str,
        location_id: str,
        rows: Iterable[dict[str, Any]],
    ) -> int:
        payload = [
            (
                tenant_id, location_id, r["cal_date"].isoformat(),
                int(bool(r["is_holiday"])), r["holiday_name"],
                int(bool(r["is_local_event"])), r["local_event_name"],
                r.get("usu_phase"), r.get("days_since_term_start"),
                int(bool(r.get("is_term_first_week", False))),
            )
            for r in rows
        ]
        if not payload:
            return 0
        columns = ", ".join(_CALENDAR_COLUMNS)
        placeholders = ", ".join("?" * len(_CALENDAR_COLUMNS))
        self.con.executemany(
            f"""
            INSERT INTO calendar_days ({columns}) VALUES ({placeholders})
            ON CONFLICT (tenant_id, location_id, cal_date) DO UPDATE SET
                is_holiday            = excluded.is_holiday,
                holiday_name          = excluded.holiday_name,
                is_local_event        = excluded.is_local_event,
                local_event_name      = excluded.local_event_name,
                usu_phase             = excluded.usu_phase,
                days_since_term_start = excluded.days_since_term_start,
                is_term_first_week    = excluded.is_term_first_week
            """,
            payload,
        )
        self.con.commit()
        return len(payload)

    # --- ingestion --------------------------------------------------------

    def upsert_orders(self, orders: Iterable[NormalizedOrder]) -> int:
        rows = [
            (
                o.tenant_id, o.location_id, o.order_id,
                _fmt(o.created_at, to_utc=True), _fmt(o.created_at_local),
                _fmt(o.closed_at, to_utc=True), o.state, o.source_channel,
                o.total_amount_cents, o.currency, o.item_count, o.version, o.raw_payload,
            )
            for o in orders
        ]
        if not rows:
            return 0

        columns = ", ".join(_RAW_ORDER_COLUMNS)
        placeholders = ", ".join("?" * len(_RAW_ORDER_COLUMNS))
        self.con.executemany(
            f"""
            INSERT INTO raw_orders ({columns}) VALUES ({placeholders})
            ON CONFLICT (tenant_id, location_id, order_id) DO UPDATE SET
                created_at         = excluded.created_at,
                created_at_local   = excluded.created_at_local,
                closed_at          = excluded.closed_at,
                state              = excluded.state,
                source_channel     = excluded.source_channel,
                total_amount_cents = excluded.total_amount_cents,
                currency           = excluded.currency,
                item_count         = excluded.item_count,
                version            = excluded.version,
                raw_payload        = excluded.raw_payload,
                updated_at         = CURRENT_TIMESTAMP
            WHERE excluded.version >= raw_orders.version
            """,
            rows,
        )
        self.con.commit()
        return len(rows)

    def raw_order_count(self, *, tenant_id: str, location_id: str | None = None) -> int:
        if location_id:
            cur = self.con.execute(
                "SELECT COUNT(*) FROM raw_orders WHERE tenant_id = ? AND location_id = ?",
                (tenant_id, location_id),
            )
        else:
            cur = self.con.execute(
                "SELECT COUNT(*) FROM raw_orders WHERE tenant_id = ?", (tenant_id,)
            )
        return int(cur.fetchone()[0])

    def order_date_bounds(self, *, tenant_id: str, location_id: str) -> tuple[date, date] | None:
        row = self.con.execute(
            """
            SELECT MIN(date(created_at_local)), MAX(date(created_at_local))
              FROM raw_orders WHERE tenant_id = ? AND location_id = ?
            """,
            (tenant_id, location_id),
        ).fetchone()
        if not row or row[0] is None:
            return None
        return date.fromisoformat(row[0]), date.fromisoformat(row[1])

    def get_order(
        self, *, tenant_id: str, location_id: str, order_id: str
    ) -> dict[str, Any] | None:
        cur = self.con.execute(
            "SELECT * FROM raw_orders WHERE tenant_id = ? AND location_id = ? AND order_id = ?",
            (tenant_id, location_id, order_id),
        )
        row = cur.fetchone()
        if row is None:
            return None
        return dict(zip([c[0] for c in cur.description], row, strict=True))

    def fetch_buckets(
        self,
        *,
        tenant_id: str,
        location_id: str,
        start: str | None = None,
        end: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses = ["tenant_id = ?", "location_id = ?"]
        params: list[Any] = [tenant_id, location_id]
        if start:
            clauses.append("bucket_start >= ?")
            params.append(start)
        if end:
            clauses.append("bucket_start < ?")
            params.append(end)
        cur = self.con.execute(
            f"SELECT * FROM volume_buckets WHERE {' AND '.join(clauses)} ORDER BY bucket_start",
            params,
        )
        names = [c[0] for c in cur.description]
        return [dict(zip(names, row, strict=True)) for row in cur.fetchall()]

    # --- checkpointing ----------------------------------------------------

    def start_window(
        self, *, tenant_id: str, location_id: str, window_start: datetime, window_end: datetime
    ) -> None:
        self.con.execute(
            """
            INSERT INTO backfill_runs
                (tenant_id, location_id, window_start, window_end, status, started_at)
            VALUES (?, ?, ?, ?, 'running', CURRENT_TIMESTAMP)
            ON CONFLICT (tenant_id, location_id, window_start) DO UPDATE SET
                window_end = excluded.window_end,
                status     = 'running',
                started_at = CURRENT_TIMESTAMP,
                error      = NULL
            """,
            (tenant_id, location_id, _fmt(window_start, to_utc=True), _fmt(window_end, to_utc=True)),
        )
        self.con.commit()

    def finish_window(
        self,
        *,
        tenant_id: str,
        location_id: str,
        window_start: datetime,
        status: str,
        orders_seen: int = 0,
        rows_written: int = 0,
        error: str | None = None,
    ) -> None:
        self.con.execute(
            """
            UPDATE backfill_runs
               SET status = ?, orders_seen = ?, rows_written = ?, error = ?,
                   finished_at = CURRENT_TIMESTAMP
             WHERE tenant_id = ? AND location_id = ? AND window_start = ?
            """,
            (status, orders_seen, rows_written, error, tenant_id, location_id,
             _fmt(window_start, to_utc=True)),
        )
        self.con.commit()

    def completed_windows(self, *, tenant_id: str, location_id: str) -> set[datetime]:
        from datetime import UTC

        rows = self.con.execute(
            """
            SELECT window_start FROM backfill_runs
             WHERE tenant_id = ? AND location_id = ? AND status = 'complete'
            """,
            (tenant_id, location_id),
        ).fetchall()
        return {datetime.strptime(r[0], TS_FORMAT).replace(tzinfo=UTC) for r in rows}

    # --- transform --------------------------------------------------------

    def build_buckets(
        self,
        *,
        tenant_id: str,
        location_id: str,
        include_states: Sequence[str] = ("COMPLETED", "OPEN"),
    ) -> int:
        state_list = _validated_states(include_states)

        bounds = self.con.execute(
            """
            SELECT MIN(created_at_local), MAX(created_at_local)
              FROM raw_orders WHERE tenant_id = ? AND location_id = ?
            """,
            (tenant_id, location_id),
        ).fetchone()

        if not bounds or bounds[0] is None:
            log.warning("no orders for %s/%s; nothing to bucket", tenant_id, location_id)
            return 0

        first = datetime.strptime(bounds[0], TS_FORMAT)
        last = datetime.strptime(bounds[1], TS_FORMAT)
        spine_start = first.replace(hour=0, minute=0, second=0, microsecond=0)
        spine_end = last.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)

        select_sql = BUCKETS_SQL.read_text().format(states=state_list)

        self.con.execute(
            "DELETE FROM volume_buckets WHERE tenant_id = ? AND location_id = ?",
            (tenant_id, location_id),
        )
        columns = ", ".join(_BUCKET_COLUMNS)
        self.con.execute(
            f"INSERT INTO volume_buckets ({columns}) {select_sql}",
            {
                "tenant_id": tenant_id,
                "location_id": location_id,
                "spine_start": _fmt(spine_start),
                "spine_end": _fmt(spine_end),
            },
        )
        self.con.commit()
        return int(
            self.con.execute(
                "SELECT COUNT(*) FROM volume_buckets WHERE tenant_id = ? AND location_id = ?",
                (tenant_id, location_id),
            ).fetchone()[0]
        )

    # --- item level -------------------------------------------------------

    def upsert_order_items(self, items: Iterable[Any]) -> int:
        rows = [
            (
                i.tenant_id, i.location_id, i.order_id, i.line_uid, i.item_key,
                i.catalog_object_id, i.item_name, i.variation_name, i.category,
                i.quantity, i.gross_sales_cents, i.total_money_cents,
                _fmt(i.created_at_local), i.state,
            )
            for i in items
        ]
        if not rows:
            return 0
        columns = ", ".join(_ITEM_COLUMNS)
        placeholders = ", ".join("?" * len(_ITEM_COLUMNS))
        self.con.executemany(
            f"""
            INSERT INTO raw_order_items ({columns}) VALUES ({placeholders})
            ON CONFLICT (tenant_id, location_id, order_id, line_uid) DO UPDATE SET
                item_key          = excluded.item_key,
                catalog_object_id = excluded.catalog_object_id,
                item_name         = excluded.item_name,
                variation_name    = excluded.variation_name,
                category          = excluded.category,
                quantity          = excluded.quantity,
                gross_sales_cents = excluded.gross_sales_cents,
                total_money_cents = excluded.total_money_cents,
                created_at_local  = excluded.created_at_local,
                state             = excluded.state
            """,
            rows,
        )
        self.con.commit()
        return len(rows)

    def iter_order_payloads(self, *, tenant_id: str, location_id: str):
        """Stream (order_id, created_at_local, state, raw_payload) for re-parsing."""
        cur = self.con.execute(
            """
            SELECT order_id, created_at_local, state, raw_payload
              FROM raw_orders
             WHERE tenant_id = ? AND location_id = ? AND raw_payload IS NOT NULL
             ORDER BY created_at_local
            """,
            (tenant_id, location_id),
        )
        while True:
            batch = cur.fetchmany(1000)
            if not batch:
                return
            for order_id, created_local, state, payload in batch:
                yield order_id, datetime.strptime(created_local, TS_FORMAT), state, payload

    def raw_order_item_count(self, *, tenant_id: str, location_id: str) -> int:
        return int(
            self.con.execute(
                "SELECT COUNT(*) FROM raw_order_items WHERE tenant_id = ? AND location_id = ?",
                (tenant_id, location_id),
            ).fetchone()[0]
        )

    def rebuild_menu_items(self, *, tenant_id: str, location_id: str) -> int:
        """Rebuild the menu dimension from observed line items.

        NOTE: item_name uses MAX() across rows sharing an item_key. Identical for
        the normal case of one name per key; a renamed item picks the
        alphabetically-last name until a Catalog API sync exists.
        """
        self.con.execute(
            "DELETE FROM menu_items WHERE tenant_id = ? AND location_id = ?",
            (tenant_id, location_id),
        )
        self.con.execute(
            """
            INSERT INTO menu_items
                (tenant_id, location_id, item_key, catalog_object_id, item_name,
                 variation_name, category, first_seen_local, last_seen_local,
                 orders_with_item, total_quantity)
            SELECT tenant_id, location_id, item_key,
                   MAX(catalog_object_id), MAX(item_name), MAX(variation_name),
                   MAX(category), MIN(created_at_local), MAX(created_at_local),
                   COUNT(DISTINCT order_id), SUM(quantity)
              FROM raw_order_items
             WHERE tenant_id = ? AND location_id = ?
             GROUP BY tenant_id, location_id, item_key
            """,
            (tenant_id, location_id),
        )
        self.con.commit()
        return int(
            self.con.execute(
                "SELECT COUNT(*) FROM menu_items WHERE tenant_id = ? AND location_id = ?",
                (tenant_id, location_id),
            ).fetchone()[0]
        )

    def build_item_buckets(
        self,
        *,
        tenant_id: str,
        location_id: str,
        include_states: Sequence[str] = ("COMPLETED", "OPEN"),
    ) -> int:
        state_list = _validated_states(include_states)
        select_sql = ITEM_BUCKETS_SQL.read_text().format(states=state_list)
        self.con.execute(
            "DELETE FROM item_buckets WHERE tenant_id = ? AND location_id = ?",
            (tenant_id, location_id),
        )
        columns = ", ".join(_ITEM_BUCKET_COLUMNS)
        self.con.execute(
            f"INSERT INTO item_buckets ({columns}) {select_sql}",
            {"tenant_id": tenant_id, "location_id": location_id},
        )
        self.con.commit()
        return int(
            self.con.execute(
                "SELECT COUNT(*) FROM item_buckets WHERE tenant_id = ? AND location_id = ?",
                (tenant_id, location_id),
            ).fetchone()[0]
        )

    def build_item_mix(self, *, tenant_id: str, location_id: str) -> int:
        select_sql = ITEM_MIX_SQL.read_text().format(
            p_tenant=":tenant_id", p_location=":location_id"
        )
        params = {"tenant_id": tenant_id, "location_id": location_id}

        self.con.execute(
            "DELETE FROM item_mix_profile WHERE tenant_id = ? AND location_id = ?",
            (tenant_id, location_id),
        )
        columns = ", ".join(_MIX_COLUMNS)
        self.con.execute(f"INSERT INTO item_mix_profile ({columns}) {select_sql}", params)

        # Thresholds make the profile usable on a PREDICTED order count instead
        # of only in hindsight.
        self.con.execute(
            "DELETE FROM volume_band_thresholds WHERE tenant_id = ? AND location_id = ?",
            (tenant_id, location_id),
        )
        self.con.execute(
            """
            INSERT INTO volume_band_thresholds
                (tenant_id, location_id, day_of_week, daypart, volume_band,
                 min_orders, max_orders, n_buckets)
            SELECT tenant_id, location_id, day_of_week, daypart, volume_band,
                   MIN(order_count), MAX(order_count), COUNT(*)
              FROM volume_buckets
             WHERE tenant_id = ? AND location_id = ? AND volume_band IS NOT NULL
             GROUP BY tenant_id, location_id, day_of_week, daypart, volume_band
            """,
            (tenant_id, location_id),
        )
        self.con.commit()
        return int(
            self.con.execute(
                "SELECT COUNT(*) FROM item_mix_profile WHERE tenant_id = ? AND location_id = ?",
                (tenant_id, location_id),
            ).fetchone()[0]
        )

    def fetch_mix(
        self,
        *,
        tenant_id: str,
        location_id: str,
        day_of_week: int,
        daypart: str,
        volume_band: str,
        limit: int = 15,
    ) -> list[dict[str, Any]]:
        cur = self.con.execute(
            """
            SELECT item_name, category, item_key, qty_per_order, share_of_quantity,
                   attach_rate, observed_orders, observed_quantity
              FROM item_mix_profile
             WHERE tenant_id = ? AND location_id = ? AND day_of_week = ?
               AND daypart = ? AND volume_band = ?
             ORDER BY share_of_quantity DESC
             LIMIT ?
            """,
            (tenant_id, location_id, day_of_week, daypart, volume_band, limit),
        )
        names = [c[0] for c in cur.description]
        return [dict(zip(names, row, strict=True)) for row in cur.fetchall()]

    def band_thresholds(self, *, tenant_id: str, location_id: str) -> list[dict[str, Any]]:
        cur = self.con.execute(
            """
            SELECT day_of_week, daypart, volume_band, min_orders, max_orders, n_buckets
              FROM volume_band_thresholds
             WHERE tenant_id = ? AND location_id = ?
             ORDER BY day_of_week, daypart, min_orders
            """,
            (tenant_id, location_id),
        )
        names = [c[0] for c in cur.description]
        return [dict(zip(names, row, strict=True)) for row in cur.fetchall()]

    # --- reporting --------------------------------------------------------

    def summary(self, *, tenant_id: str, location_id: str) -> dict[str, Any]:
        orders = self.con.execute(
            """
            SELECT COUNT(*), MIN(created_at_local), MAX(created_at_local),
                   COUNT(DISTINCT date(created_at_local)), SUM(total_amount_cents)
              FROM raw_orders WHERE tenant_id = ? AND location_id = ?
            """,
            (tenant_id, location_id),
        ).fetchone()

        per_day = [
            r[0]
            for r in self.con.execute(
                """
                SELECT COUNT(*) FROM raw_orders
                 WHERE tenant_id = ? AND location_id = ?
                 GROUP BY date(created_at_local)
                """,
                (tenant_id, location_id),
            ).fetchall()
        ]

        buckets = self.con.execute(
            """
            SELECT COUNT(*), MIN(bucket_start), MAX(bucket_start),
                   SUM(CASE WHEN order_count = 0 THEN 1 ELSE 0 END),
                   SUM(CASE WHEN is_open = 1 THEN 1 ELSE 0 END),
                   MAX(order_count)
              FROM volume_buckets WHERE tenant_id = ? AND location_id = ?
            """,
            (tenant_id, location_id),
        ).fetchone()

        channels = self.con.execute(
            "SELECT source_channel, COUNT(*) FROM raw_orders "
            "WHERE tenant_id = ? AND location_id = ? GROUP BY 1 ORDER BY 2 DESC",
            (tenant_id, location_id),
        ).fetchall()
        states = self.con.execute(
            "SELECT state, COUNT(*) FROM raw_orders "
            "WHERE tenant_id = ? AND location_id = ? GROUP BY 1 ORDER BY 2 DESC",
            (tenant_id, location_id),
        ).fetchall()

        item_rows = self.con.execute(
            """
            SELECT
              (SELECT COUNT(*) FROM raw_order_items WHERE tenant_id=? AND location_id=?),
              (SELECT COUNT(*) FROM menu_items      WHERE tenant_id=? AND location_id=?),
              (SELECT COUNT(*) FROM item_buckets    WHERE tenant_id=? AND location_id=?),
              (SELECT COUNT(*) FROM item_mix_profile WHERE tenant_id=? AND location_id=?)
            """,
            (tenant_id, location_id) * 4,
        ).fetchone()

        return {
            "orders_total": orders[0],
            "item_rows": item_rows[0],
            "menu_items": item_rows[1],
            "item_bucket_rows": item_rows[2],
            "mix_profile_rows": item_rows[3],
            "first_order_local": orders[1],
            "last_order_local": orders[2],
            "distinct_days": orders[3],
            "gross_revenue_cents": orders[4] or 0,
            "orders_per_day_min": min(per_day) if per_day else None,
            "orders_per_day_max": max(per_day) if per_day else None,
            "orders_per_day_mean": statistics.fmean(per_day) if per_day else None,
            "orders_per_day_median": statistics.median(per_day) if per_day else None,
            "buckets_total": buckets[0],
            "bucket_first": buckets[1],
            "bucket_last": buckets[2],
            "buckets_zero": buckets[3],
            "buckets_open": buckets[4],
            "busiest_bucket_orders": buckets[5],
            "by_channel": dict(channels),
            "by_state": dict(states),
        }
