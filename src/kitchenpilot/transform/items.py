"""Derive item history from orders already on disk.

The payoff for storing `raw_orders.raw_payload` in Phase 1: item-level history
for the entire backfill is a local re-parse, not a second two-year pull from
Square. No extra API calls, no rate-limit budget, no waiting.
"""

from __future__ import annotations

import json
import logging

from kitchenpilot.square.line_items import NormalizedOrderItem, normalize_line_items
from kitchenpilot.storage.base import OrderStore
from kitchenpilot.transform.menu import Menu

log = logging.getLogger(__name__)

BATCH_SIZE = 2000


def reparse_items(
    store: OrderStore,
    *,
    tenant_id: str,
    location_id: str,
    menu: Menu,
    batch_size: int = BATCH_SIZE,
) -> tuple[int, int]:
    """Parse every stored order payload into raw_order_items.

    Returns (orders_scanned, item_rows_written). Idempotent: the upsert is keyed
    on (tenant, location, order_id, line_uid), so re-running converges.
    """
    category_map = menu.category_map()
    batch: list[NormalizedOrderItem] = []
    orders = 0
    written = 0
    unparseable = 0

    for order_id, created_at_local, state, payload in store.iter_order_payloads(
        tenant_id=tenant_id, location_id=location_id
    ):
        orders += 1
        try:
            raw = json.loads(payload)
        except (TypeError, ValueError):
            unparseable += 1
            continue

        batch.extend(
            normalize_line_items(
                raw,
                tenant_id=tenant_id,
                location_id=location_id,
                order_id=order_id,
                created_at_local=created_at_local,
                state=state,
                category_map=category_map,
            )
        )
        if len(batch) >= batch_size:
            written += store.upsert_order_items(batch)
            batch = []

    if batch:
        written += store.upsert_order_items(batch)

    if unparseable:
        log.warning("%d order payloads could not be parsed as JSON", unparseable)
    log.info("re-parsed %d orders into %d item rows", orders, written)
    return orders, written
