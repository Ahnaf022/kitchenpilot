"""Square Order JSON -> the flat row shape the rest of the pipeline expects.

Decisions encoded here
----------------------
* ``CANCELED`` orders are excluded from demand by default. A voided ticket that
  never fired is not kitchen load. Keep the flag configurable, because a shop
  that voids-and-reopens frequently would want them counted once.
* Quantities arrive as *strings* in Square's payload. Coercing them silently to
  int has bitten enough people that it is done explicitly, with a fallback.
* ``version`` is carried through and is the guard against out-of-order webhook
  delivery -- Square explicitly does not guarantee ordering, so a stale
  ``order.updated`` must never overwrite a newer one.
"""
from __future__ import annotations

import datetime as dt
from typing import Any, Iterable

import pandas as pd

NORMALIZED_COLUMNS = [
    "order_id", "location_id", "version", "state", "source_name",
    "created_at", "updated_at", "closed_at",
    "item_qty", "line_item_count", "net_amount_cents",
]

DEMAND_STATES = ("COMPLETED", "OPEN")


def _ts(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


def _qty(raw: Any) -> float:
    try:
        return float(raw)
    except (TypeError, ValueError):
        return 1.0


def normalize_order(order: dict) -> dict | None:
    """Flatten one Square Order. Returns None if it carries no usable timestamp."""
    created = _ts(order.get("created_at"))
    if created is None:
        return None

    line_items = order.get("line_items") or []
    item_qty = sum(_qty(li.get("quantity")) for li in line_items)

    net = (
        (order.get("net_amounts") or {}).get("total_money")
        or order.get("total_money")
        or {}
    )

    return {
        "order_id": order.get("id"),
        "location_id": order.get("location_id"),
        "version": int(order.get("version") or 1),
        "state": order.get("state"),
        # Kiosk vs POS vs online all land here -- this is how you tell them apart.
        "source_name": (order.get("source") or {}).get("name"),
        "created_at": created,
        "updated_at": _ts(order.get("updated_at")),
        "closed_at": _ts(order.get("closed_at")),
        "item_qty": float(item_qty),
        "line_item_count": len(line_items),
        "net_amount_cents": int(net.get("amount") or 0),
    }


def normalize_orders(
    orders: Iterable[dict], *, demand_states: tuple[str, ...] = DEMAND_STATES
) -> pd.DataFrame:
    rows = []
    for o in orders:
        row = normalize_order(o)
        if row is None:
            continue
        if demand_states and row["state"] not in demand_states:
            continue
        rows.append(row)
    if not rows:
        return pd.DataFrame(columns=NORMALIZED_COLUMNS)
    return pd.DataFrame.from_records(rows)[NORMALIZED_COLUMNS]


def extract_event(payload: dict) -> dict:
    """Pull the fields we index on out of a Square webhook envelope."""
    data = payload.get("data") or {}
    obj = data.get("object") or {}
    order = obj.get("order") or obj.get("order_created") or obj.get("order_updated")
    payment = obj.get("payment")
    target = order or payment or {}
    return {
        "event_id": payload.get("event_id"),
        "event_type": payload.get("type"),
        "merchant_id": payload.get("merchant_id"),
        "created_at": payload.get("created_at"),
        "object_type": data.get("type"),
        "object_id": data.get("id") or target.get("id"),
        "location_id": target.get("location_id"),
        "order": order,
        "payment": payment,
    }
