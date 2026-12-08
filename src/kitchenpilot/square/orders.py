"""SearchOrders paging and normalization into the raw_orders shape.

Paging strategy: the 2-year range is chunked into calendar-month windows and
each window is paged to exhaustion before moving on. Two reasons:

1. Resumability. A crash or exhausted retry budget resumes at the last
   completed window instead of restarting the whole backfill.
2. Cursor lifetime. Long-lived SearchOrders cursors are a known sharp edge;
   month windows keep each cursor short-lived.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from kitchenpilot.square.protocol import SupportsSquarePost

log = logging.getLogger(__name__)

SEARCH_ORDERS_PATH = "/v2/orders/search"

# Square's Order.source.name is a free-form application label, not an enum.
# Normalize the well-known ones; anything else is kept verbatim so no channel
# is silently lost.
_CHANNEL_ALIASES = {
    "square point of sale": "pos",
    "point of sale": "pos",
    "square pos": "pos",
    "square kiosk": "kiosk",
    "kiosk": "kiosk",
    "square online": "online",
    "online store": "online",
    "square online store": "online",
    "ecommerce api": "online",
    "square invoices": "invoice",
    "external": "external",
}


@dataclass(frozen=True, slots=True)
class NormalizedOrder:
    """One row destined for raw_orders."""

    tenant_id: str
    location_id: str
    order_id: str
    created_at: datetime          # UTC, tz-aware
    created_at_local: datetime    # location-local, naive (bucketing key)
    closed_at: datetime | None
    state: str
    source_channel: str
    total_amount_cents: int
    currency: str
    item_count: int
    version: int
    raw_payload: str              # JSON text; item-level parsing deferred to a later phase

    def as_row(self) -> tuple:
        return (
            self.tenant_id,
            self.location_id,
            self.order_id,
            self.created_at,
            self.created_at_local,
            self.closed_at,
            self.state,
            self.source_channel,
            self.total_amount_cents,
            self.currency,
            self.item_count,
            self.version,
            self.raw_payload,
        )


def parse_square_timestamp(value: str | None) -> datetime | None:
    """Square emits RFC 3339 timestamps, usually with a trailing Z."""
    if not value:
        return None
    cleaned = value.replace("Z", "+00:00")
    parsed = datetime.fromisoformat(cleaned)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def normalize_channel(source: dict[str, Any] | None) -> str:
    name = (source or {}).get("name")
    if not name:
        return "unknown"
    return _CHANNEL_ALIASES.get(name.strip().lower(), name.strip().lower())


def count_items(line_items: list[dict[str, Any]] | None) -> int:
    """Sum line-item quantities.

    v1 stores a count only — no item-level ingestion. Square sends quantity as a
    string and it may be fractional for weight-priced goods, so round to the
    nearest whole unit rather than truncating a 0.5 lb item to zero.
    """
    total = Decimal(0)
    for item in line_items or []:
        raw = item.get("quantity")
        if raw is None:
            continue
        try:
            total += Decimal(str(raw))
        except (ArithmeticError, ValueError):
            log.warning("unparseable line item quantity %r", raw)
    return int(total.to_integral_value(rounding="ROUND_HALF_UP"))


def normalize_order(
    raw: dict[str, Any],
    *,
    tenant_id: str,
    location_tz: str,
) -> NormalizedOrder:
    """Map a Square Order object onto the raw_orders row shape."""
    created_at = parse_square_timestamp(raw.get("created_at"))
    if created_at is None:
        raise ValueError(f"order {raw.get('id')!r} has no created_at")

    tz = ZoneInfo(location_tz)
    total_money = raw.get("total_money") or {}

    return NormalizedOrder(
        tenant_id=tenant_id,
        location_id=raw.get("location_id") or "",
        order_id=raw["id"],
        created_at=created_at,
        # Naive local wall-clock. Bucketing, day-of-week and hour-of-day are all
        # local concepts for a restaurant; bucketing in UTC shifts every feature
        # by the offset and smears across DST.
        created_at_local=created_at.astimezone(tz).replace(tzinfo=None),
        closed_at=parse_square_timestamp(raw.get("closed_at")),
        state=raw.get("state") or "UNKNOWN",
        source_channel=normalize_channel(raw.get("source")),
        total_amount_cents=int(total_money.get("amount") or 0),
        currency=total_money.get("currency") or "USD",
        item_count=count_items(raw.get("line_items")),
        version=int(raw.get("version") or 0),
        raw_payload=json.dumps(raw, separators=(",", ":"), sort_keys=True),
    )


def month_windows(start: datetime, end: datetime) -> Iterator[tuple[datetime, datetime]]:
    """Yield half-open [window_start, window_end) calendar-month windows."""
    if start >= end:
        return
    cursor = start.astimezone(UTC)
    end = end.astimezone(UTC)
    while cursor < end:
        if cursor.month == 12:
            nxt = cursor.replace(year=cursor.year + 1, month=1, day=1)
        else:
            nxt = cursor.replace(month=cursor.month + 1, day=1)
        nxt = nxt.replace(hour=0, minute=0, second=0, microsecond=0)
        yield cursor, min(nxt, end)
        cursor = nxt


def iter_orders_in_window(
    client: SupportsSquarePost,
    *,
    location_id: str,
    window_start: datetime,
    window_end: datetime,
    page_limit: int = 500,
) -> Iterator[dict[str, Any]]:
    """Page SearchOrders over one window, yielding raw Order objects.

    Square requires sort_field to match the date_time_filter field, so the
    created_at filter is paired with CREATED_AT sorting.
    """
    cursor: str | None = None
    page = 0

    while True:
        body: dict[str, Any] = {
            "location_ids": [location_id],
            "limit": page_limit,
            "return_entries": False,
            "query": {
                "filter": {
                    "date_time_filter": {
                        "created_at": {
                            "start_at": _rfc3339(window_start),
                            "end_at": _rfc3339(window_end),
                        }
                    }
                },
                "sort": {"sort_field": "CREATED_AT", "sort_order": "ASC"},
            },
        }
        if cursor:
            body["cursor"] = cursor

        payload = client.post(SEARCH_ORDERS_PATH, body)
        orders = payload.get("orders") or []
        page += 1
        log.debug("window %s page %d: %d orders", window_start.date(), page, len(orders))

        yield from orders

        cursor = payload.get("cursor")
        if not cursor:
            return
        if not orders:
            # Defensive: a cursor with no rows would otherwise spin forever.
            log.warning("empty page with a cursor present; stopping window early")
            return


def _rfc3339(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def default_backfill_range(years: int = 2, *, now: datetime | None = None) -> tuple[datetime, datetime]:
    """Default range: `years` back from today, through now."""
    end = (now or datetime.now(UTC)).astimezone(UTC)
    start = end - timedelta(days=365 * years)
    return start.replace(hour=0, minute=0, second=0, microsecond=0), end
