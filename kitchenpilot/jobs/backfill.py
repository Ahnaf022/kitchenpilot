"""Historical backfill: Square Orders API -> orders -> volume_buckets.

Shape of the job
----------------
1. Ask the account how far back its data actually goes. Do not assume two
   years exist. ``find_earliest_order_at`` is one cheap ascending page; the
   location's own ``created_at`` is a second, free upper bound.
2. Walk the range in monthly chunks. One giant pull is the classic way to
   discover Square's rate limits the hard way, and a chunk that fails can be
   retried on its own instead of restarting the whole backfill.
3. Checkpoint after every chunk, so an interrupted backfill resumes rather
   than starts over.
4. Rebuild the bucket series once at the end, over the full realized range.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
from pathlib import Path

import pandas as pd

from ..adapters import db
from ..adapters.normalize import normalize_orders
from ..adapters.square_client import SquareClient
from ..config import SETTINGS

log = logging.getLogger(__name__)
CHECKPOINT = Path(".kp_backfill_checkpoint.json")


def month_chunks(start: dt.datetime, end: dt.datetime):
    cur = start
    while cur < end:
        nxt = (cur.replace(day=1) + dt.timedelta(days=32)).replace(
            day=1, hour=0, minute=0, second=0, microsecond=0
        )
        yield cur, min(nxt, end)
        cur = nxt


def _load_checkpoint() -> dict:
    if CHECKPOINT.exists():
        return json.loads(CHECKPOINT.read_text())
    return {}


def _save_checkpoint(data: dict) -> None:
    CHECKPOINT.write_text(json.dumps(data, default=str, indent=2))


def discover_range(client: SquareClient, location_id: str) -> tuple[dt.datetime | None, dt.datetime]:
    """Return (earliest_order_at, now). Prints what it found rather than assuming."""
    now = dt.datetime.now(dt.timezone.utc)
    opened = client.location_opened_at(location_id)
    earliest = client.find_earliest_order_at([location_id], floor=opened or None)
    if earliest:
        span_days = (now - earliest).days
        log.info(
            "earliest order %s (%.2f years of history available)",
            earliest.isoformat(), span_days / 365.25,
        )
    else:
        log.warning("no orders found for location %s", location_id)
    return earliest, now


def run(
    location_id: str | None = None,
    *,
    since: dt.datetime | None = None,
    max_years: float = 2.0,
    resume: bool = True,
    persist: bool = True,
) -> pd.DataFrame:
    location_id = location_id or SETTINGS.square_location_id
    if not location_id:
        raise RuntimeError("SQUARE_LOCATION_ID is not set and no location_id was passed")

    with SquareClient() as client:
        earliest, now = discover_range(client, location_id)
        if earliest is None:
            return pd.DataFrame()

        floor = now - dt.timedelta(days=365.25 * max_years)
        start = max(earliest, floor)
        if since:
            start = max(start, since)

        ckpt = _load_checkpoint() if resume else {}
        done = set(ckpt.get(location_id, {}).get("chunks_done", []))

        all_rows: list[pd.DataFrame] = []
        for c0, c1 in month_chunks(start, now):
            key = c0.strftime("%Y-%m")
            if key in done:
                log.info("chunk %s already done, skipping", key)
                continue
            orders = list(client.search_orders([location_id], c0, c1))
            rows = normalize_orders(orders)
            log.info("chunk %s: %d raw orders -> %d demand rows", key, len(orders), len(rows))
            if persist and not rows.empty:
                db.upsert_orders(rows)
            if not rows.empty:
                all_rows.append(rows)
            done.add(key)
            ckpt.setdefault(location_id, {})["chunks_done"] = sorted(done)
            ckpt[location_id]["updated_at"] = now.isoformat()
            _save_checkpoint(ckpt)

    if persist:
        db.rebuild_buckets(location_id, start, now)

    return pd.concat(all_rows, ignore_index=True) if all_rows else pd.DataFrame()
