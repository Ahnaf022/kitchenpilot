"""Backfill orchestration: month windows, checkpointing, idempotent writes."""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

from kitchenpilot.square.errors import SquareAPIError
from kitchenpilot.square.orders import (
    NormalizedOrder,
    iter_orders_in_window,
    month_windows,
    normalize_order,
)
from kitchenpilot.square.protocol import SupportsSquarePost
from kitchenpilot.storage.base import OrderStore

log = logging.getLogger(__name__)

BATCH_SIZE = 500


@dataclass(slots=True)
class BackfillResult:
    windows_attempted: int = 0
    windows_completed: int = 0
    windows_skipped: int = 0
    windows_failed: int = 0
    orders_seen: int = 0
    rows_written: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "windows_attempted": self.windows_attempted,
            "windows_completed": self.windows_completed,
            "windows_skipped": self.windows_skipped,
            "windows_failed": self.windows_failed,
            "orders_seen": self.orders_seen,
            "rows_written": self.rows_written,
        }


def _batched(items: Iterable[NormalizedOrder], size: int) -> Iterable[list[NormalizedOrder]]:
    batch: list[NormalizedOrder] = []
    for item in items:
        batch.append(item)
        if len(batch) >= size:
            yield batch
            batch = []
    if batch:
        yield batch


def run_backfill(
    *,
    client: SupportsSquarePost,
    store: OrderStore,
    tenant_id: str,
    location_id: str,
    location_tz: str,
    start: datetime,
    end: datetime,
    page_limit: int = 500,
    resume: bool = True,
) -> BackfillResult:
    """Backfill [start, end) one calendar month at a time.

    Idempotency comes from the upsert, not from Square: re-running any window,
    or the whole range, converges to the same rows.
    """
    result = BackfillResult()
    already_done = store.completed_windows(tenant_id=tenant_id, location_id=location_id) if resume else set()

    for window_start, window_end in month_windows(start, end):
        result.windows_attempted += 1

        if window_start in already_done:
            result.windows_skipped += 1
            log.info("skipping completed window %s", window_start.date())
            continue

        store.start_window(
            tenant_id=tenant_id,
            location_id=location_id,
            window_start=window_start,
            window_end=window_end,
        )

        seen = 0
        written = 0
        try:
            raw_orders = iter_orders_in_window(
                client,
                location_id=location_id,
                window_start=window_start,
                window_end=window_end,
                page_limit=page_limit,
            )
            normalized = (
                normalize_order(raw, tenant_id=tenant_id, location_tz=location_tz)
                for raw in raw_orders
            )
            for batch in _batched(normalized, BATCH_SIZE):
                seen += len(batch)
                written += store.upsert_orders(batch)
        except (SquareAPIError, ValueError, KeyError) as exc:
            result.windows_failed += 1
            store.finish_window(
                tenant_id=tenant_id,
                location_id=location_id,
                window_start=window_start,
                status="failed",
                orders_seen=seen,
                rows_written=written,
                error=str(exc)[:500],
            )
            log.error("window %s failed: %s", window_start.date(), exc)
            # Keep going: one bad month should not abandon two years of backfill.
            continue

        store.finish_window(
            tenant_id=tenant_id,
            location_id=location_id,
            window_start=window_start,
            status="complete",
            orders_seen=seen,
            rows_written=written,
        )
        result.windows_completed += 1
        result.orders_seen += seen
        result.rows_written += written
        log.info("window %s: %d orders", window_start.date(), seen)

    return result
