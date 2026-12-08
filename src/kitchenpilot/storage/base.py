"""Storage protocol — the single seam a Postgres backend slots into.

Nothing outside `storage/` knows which engine is behind this. Swapping DuckDB
for Postgres means writing a second implementation of this protocol, not
rewriting the ingestion or transform layers.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import date, datetime
from typing import Any, Protocol, runtime_checkable

from kitchenpilot.square.orders import NormalizedOrder

# Square's Order.state enum. Guards the one place a value is interpolated into
# SQL rather than bound as a parameter (a state list cannot be a bind variable).
VALID_ORDER_STATES = frozenset({"OPEN", "COMPLETED", "CANCELED", "DRAFT", "UNKNOWN"})


def validated_states(states: Sequence[str]) -> str:
    """Turn a state list into a SQL literal list, refusing anything off-enum."""
    upper = [s.upper() for s in states]
    if not upper:
        raise ValueError("include_states must not be empty")
    invalid = set(upper) - VALID_ORDER_STATES
    if invalid:
        raise ValueError(f"unknown order state(s): {sorted(invalid)}")
    return ", ".join(f"'{s}'" for s in upper)


@runtime_checkable
class OrderStore(Protocol):
    """Everything Phase 1 needs from a database."""

    # --- schema -----------------------------------------------------------
    def migrate(self) -> None:
        """Create tables if absent. Safe to call repeatedly."""

    def close(self) -> None: ...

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
    ) -> None: ...

    def set_business_hours(
        self,
        *,
        tenant_id: str,
        location_id: str,
        hours: Sequence[tuple[int, str | None, str | None]],
    ) -> None:
        """hours: (day_of_week 0=Mon, open 'HH:MM', close 'HH:MM'); None/None = closed."""

    def upsert_calendar_days(
        self,
        *,
        tenant_id: str,
        location_id: str,
        rows: Iterable[tuple[date, bool, str | None, bool, str | None]],
    ) -> int: ...

    # --- ingestion --------------------------------------------------------
    def upsert_orders(self, orders: Iterable[NormalizedOrder]) -> int:
        """Insert or update by primary key. Returns rows staged.

        MUST be idempotent: replaying the same orders leaves row count unchanged.
        """

    def raw_order_count(self, *, tenant_id: str, location_id: str | None = None) -> int: ...

    def order_date_bounds(
        self, *, tenant_id: str, location_id: str
    ) -> tuple[date, date] | None:
        """First and last local calendar date present in raw_orders, or None."""

    def get_order(
        self, *, tenant_id: str, location_id: str, order_id: str
    ) -> dict[str, Any] | None:
        """One raw_orders row as a dict, or None."""

    def fetch_buckets(
        self,
        *,
        tenant_id: str,
        location_id: str,
        start: str | None = None,
        end: str | None = None,
    ) -> list[dict[str, Any]]:
        """volume_buckets rows as dicts, ordered by bucket_start.

        `start`/`end` are 'YYYY-MM-DD HH:MM:SS' strings; `end` is exclusive.
        """

    # --- checkpointing ----------------------------------------------------
    def start_window(
        self, *, tenant_id: str, location_id: str, window_start: datetime, window_end: datetime
    ) -> None: ...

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
    ) -> None: ...

    def completed_windows(self, *, tenant_id: str, location_id: str) -> set[datetime]: ...

    # --- transform --------------------------------------------------------
    def build_buckets(
        self,
        *,
        tenant_id: str,
        location_id: str,
        include_states: Sequence[str] = ("COMPLETED", "OPEN"),
    ) -> int:
        """Rebuild volume_buckets for one location. Returns rows written."""

    # --- item level -------------------------------------------------------
    def upsert_order_items(self, items: Iterable[Any]) -> int:
        """Insert or update line items by (tenant, location, order, line_uid)."""

    def iter_order_payloads(self, *, tenant_id: str, location_id: str) -> Any:
        """Stream (order_id, created_at_local, state, raw_payload) for re-parsing.

        This is what lets item history be derived from an existing backfill
        without pulling anything from Square a second time.
        """

    def raw_order_item_count(self, *, tenant_id: str, location_id: str) -> int: ...

    def rebuild_menu_items(self, *, tenant_id: str, location_id: str) -> int: ...

    def build_item_buckets(
        self,
        *,
        tenant_id: str,
        location_id: str,
        include_states: Sequence[str] = ("COMPLETED", "OPEN"),
    ) -> int:
        """Rebuild the sparse (bucket, item) table. Returns rows written."""

    def build_item_mix(self, *, tenant_id: str, location_id: str) -> int:
        """Rebuild item_mix_profile and volume_band_thresholds."""

    def fetch_mix(
        self,
        *,
        tenant_id: str,
        location_id: str,
        day_of_week: int,
        daypart: str,
        volume_band: str,
        limit: int = 15,
    ) -> list[dict[str, Any]]: ...

    def band_thresholds(self, *, tenant_id: str, location_id: str) -> list[dict[str, Any]]: ...

    # --- reporting --------------------------------------------------------
    def summary(self, *, tenant_id: str, location_id: str) -> dict[str, Any]: ...
