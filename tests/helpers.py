"""Shared test helpers.

Deliberately free of pytest fixtures and parametrize so the same files run
under `pytest` and under the stdlib fallback runner in tools/run_tests.py
(needed in environments where PyPI is unreachable).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from kitchenpilot.square.orders import normalize_order
from kitchenpilot.storage import available_backends, open_store

TENANT = "test-tenant"
LOCATION = "LTEST0001"
TZ = "America/Denver"

BUSINESS_HOURS = [
    (0, "11:00", "21:00"),
    (1, "11:00", "21:00"),
    (2, "11:00", "21:00"),
    (3, "11:00", "21:00"),
    (4, "11:00", "22:00"),
    (5, "11:00", "22:00"),
    (6, None, None),
]


def backends() -> list[str]:
    """Every backend constructible here. On a full install this includes DuckDB."""
    return available_backends()


def new_store(backend: str):
    """A migrated in-memory store with the test location registered."""
    store = open_store(":memory:", backend)
    store.migrate()
    store.upsert_location(
        tenant_id=TENANT, location_id=LOCATION, timezone=TZ,
        display_name="Test Kitchen", subdivision="UT",
    )
    store.set_business_hours(tenant_id=TENANT, location_id=LOCATION, hours=BUSINESS_HOURS)
    return store


def square_order(
    order_id: str,
    created_at: str,
    *,
    state: str = "COMPLETED",
    total_cents: int = 2400,
    quantity: int = 2,
    channel: str = "Square Point of Sale",
    version: int = 1,
    location_id: str = LOCATION,
    items: list[tuple[str, int, int]] | None = None,
) -> dict[str, Any]:
    """A Square-shaped Order object. `created_at` is an RFC 3339 UTC string.

    `items` is [(name, qty, unit_price_cents), ...]. When given, it drives both
    the line items and the order total, so item tests and volume tests stay
    consistent with each other.
    """
    if items is None:
        line_items = [{
            "uid": f"{order_id}-li",
            "name": "Unnamed item",
            "quantity": str(quantity),
            "item_type": "ITEM",
        }]
        order_total = total_cents
    else:
        line_items = []
        order_total = 0
        for index, (name, qty, unit_cents) in enumerate(items):
            gross = qty * unit_cents
            order_total += gross
            line_items.append({
                "uid": f"{order_id}-{index:02d}",
                "catalog_object_id": f"CAT-{name.upper().replace(' ', '-')}",
                "name": name,
                "variation_name": "Regular",
                "quantity": str(qty),
                "item_type": "ITEM",
                "base_price_money": {"amount": unit_cents, "currency": "USD"},
                "gross_sales_money": {"amount": gross, "currency": "USD"},
                "total_money": {"amount": gross, "currency": "USD"},
            })

    return {
        "id": order_id,
        "location_id": location_id,
        "created_at": created_at,
        "updated_at": created_at,
        "closed_at": created_at if state == "COMPLETED" else None,
        "state": state,
        "version": version,
        "source": {"name": channel},
        "total_money": {"amount": order_total, "currency": "USD"},
        "line_items": line_items,
    }


def normalized(*raw_orders: dict[str, Any]):
    return [normalize_order(r, tenant_id=TENANT, location_tz=TZ) for r in raw_orders]


def _parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(UTC)


class FakeSquareClient:
    """Stands in for SquareClient: satisfies SupportsSquarePost structurally.

    Honors the created_at date filter and paginates with cursors, so the window
    and paging logic in `iter_orders_in_window` is genuinely exercised rather
    than stubbed out.
    """

    def __init__(self, orders: list[dict[str, Any]], *, page_size: int | None = None) -> None:
        self.orders = sorted(orders, key=lambda o: o["created_at"])
        self.page_size = page_size
        self.calls = 0
        self.fail_on_call: int | None = None

    def post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        self.calls += 1
        if self.fail_on_call is not None and self.calls == self.fail_on_call:
            from kitchenpilot.square.errors import SquareAPIError

            raise SquareAPIError(429, {"errors": [{"code": "RATE_LIMITED"}]})

        dt_filter = body["query"]["filter"]["date_time_filter"]["created_at"]
        start = _parse(dt_filter["start_at"])
        end = _parse(dt_filter["end_at"])
        location_ids = set(body["location_ids"])

        matching = [
            o for o in self.orders
            if o["location_id"] in location_ids and start <= _parse(o["created_at"]) < end
        ]

        limit = self.page_size or body.get("limit", 500)
        offset = int(body["cursor"]) if body.get("cursor") else 0
        page = matching[offset : offset + limit]
        next_offset = offset + len(page)

        result: dict[str, Any] = {"orders": page}
        if next_offset < len(matching):
            result["cursor"] = str(next_offset)
        return result
