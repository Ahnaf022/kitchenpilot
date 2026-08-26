"""Turn landed webhook events into orders, buckets, and scores.

This is the feedback loop. It runs on every webhook (as a background task) and
also on a timer, because a webhook that never arrives must not silently stall
the pipeline -- Square guarantees delivery only on a best-effort, up-to-24-hour
retry basis and explicitly does not guarantee ordering.

Order of operations matters: upsert the order, rebuild only the buckets that
could have changed, then re-score any prediction whose bucket revision moved.
Rebuilding the whole series on every ticket would be O(history) per order.
"""
from __future__ import annotations

import datetime as dt
import logging

import pandas as pd

from ..adapters import db
from ..adapters.normalize import extract_event, normalize_order
from ..config import SETTINGS

log = logging.getLogger(__name__)

HANDLED_TYPES = {"order.created", "order.updated", "payment.updated"}
# How far either side of a changed order to recompute. One bucket of slop
# covers an order whose created_at shifts across a boundary on update.
REBUILD_PAD = dt.timedelta(hours=2)


def process_payload(payload: dict) -> dict:
    evt = extract_event(payload)
    etype = evt.get("event_type")
    result = {"event_id": evt.get("event_id"), "event_type": etype, "action": "ignored"}

    if etype not in HANDLED_TYPES:
        return result

    order = evt.get("order")

    # payment.updated carries a payment, not an order. It confirms an order we
    # may already have; the order_id on the payment is the link. We do not use
    # payment time for bucketing (see core/buckets.py) -- it only triggers a
    # refresh of the order it belongs to.
    if order is None and evt.get("payment"):
        order_id = (evt["payment"] or {}).get("order_id")
        result["action"] = "payment_noted"
        result["order_id"] = order_id
        return result

    if not order:
        return result

    row = normalize_order(order)
    if row is None or not row.get("location_id"):
        return result

    df = pd.DataFrame([row])
    db.upsert_orders(df)

    created = row["created_at"]
    db.rebuild_buckets(row["location_id"], created - REBUILD_PAD, created + REBUILD_PAD)
    scored = db.score_pending(row["location_id"])

    result.update(action="ingested", order_id=row["order_id"], rescored=scored)
    return result


def drain(limit: int = 500) -> int:
    """Process anything that landed but was never handled (crash, restart)."""
    n = 0
    for evt in db.unprocessed_events(limit):
        try:
            process_payload(evt["payload"])
            db.mark_processed(evt["event_id"])
            n += 1
        except Exception:
            log.exception("failed processing event %s", evt["event_id"])
    return n


def reconcile(location_id: str | None = None, hours: int = 24) -> int:
    """Safety net for missed webhooks.

    Square's own guidance is to reconcile rather than trust delivery. This
    re-pulls a recent window from the Orders API and rebuilds it, so a dropped
    notification costs accuracy for minutes, not forever.
    """
    from ..adapters.square_client import SquareClient
    from ..adapters.normalize import normalize_orders

    location_id = location_id or SETTINGS.square_location_id
    now = dt.datetime.now(dt.timezone.utc)
    start = now - dt.timedelta(hours=hours)
    with SquareClient() as client:
        rows = normalize_orders(client.search_orders([location_id], start, now))
    if not rows.empty:
        db.upsert_orders(rows)
    db.rebuild_buckets(location_id, start, now)
    db.score_pending(location_id)
    return len(rows)
