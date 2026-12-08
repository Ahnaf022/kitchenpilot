"""Square order line items -> the raw_order_items row shape.

v1 of KitchenPilot skipped item ingestion deliberately. Storing the full order
JSON in `raw_orders.raw_payload` meant this module could be added later and
backfill two years of item history from data already on disk — no second pull
from Square, no rate limit budget spent.

Square does not return a category on line items (categories live in the Catalog
API), so `category` is resolved from data/menu.json. An unrecognized item lands
in "other" rather than being dropped.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from kitchenpilot.transform.menu import DEFAULT_CATEGORY, item_key

log = logging.getLogger(__name__)

# Line item types that are not kitchen output and must not pollute the mix.
SKIPPED_ITEM_TYPES = {"GIFT_CARD"}


@dataclass(frozen=True, slots=True)
class NormalizedOrderItem:
    """One row destined for raw_order_items."""

    tenant_id: str
    location_id: str
    order_id: str
    line_uid: str
    item_key: str
    catalog_object_id: str | None
    item_name: str
    variation_name: str | None
    category: str
    quantity: int
    gross_sales_cents: int
    total_money_cents: int
    created_at_local: datetime
    state: str

    def as_row(self) -> tuple:
        return (
            self.tenant_id, self.location_id, self.order_id, self.line_uid,
            self.item_key, self.catalog_object_id, self.item_name, self.variation_name,
            self.category, self.quantity, self.gross_sales_cents, self.total_money_cents,
            self.created_at_local, self.state,
        )


def _cents(money: dict[str, Any] | None) -> int | None:
    if not money:
        return None
    amount = money.get("amount")
    return int(amount) if amount is not None else None


def _quantity(raw: Any) -> int:
    """Square sends quantity as a string, sometimes fractional (weight-priced)."""
    if raw is None:
        return 0
    try:
        return int(Decimal(str(raw)).to_integral_value(rounding="ROUND_HALF_UP"))
    except (ArithmeticError, ValueError):
        log.warning("unparseable line item quantity %r", raw)
        return 0


def normalize_line_items(
    raw_order: dict[str, Any],
    *,
    tenant_id: str,
    location_id: str,
    order_id: str,
    created_at_local: datetime,
    state: str,
    category_map: dict[str, str] | None = None,
) -> list[NormalizedOrderItem]:
    """Flatten one order's line items.

    `created_at_local` and `state` are denormalized onto every row so bucketing
    item mix never needs a join back to raw_orders.
    """
    categories = category_map or {}
    items: list[NormalizedOrderItem] = []

    for index, line in enumerate(raw_order.get("line_items") or []):
        if line.get("item_type") in SKIPPED_ITEM_TYPES:
            continue

        quantity = _quantity(line.get("quantity"))
        if quantity <= 0:
            continue

        name = (line.get("name") or "Unnamed item").strip()
        variation = (line.get("variation_name") or "").strip() or None
        catalog_id = line.get("catalog_object_id")

        base_price = _cents(line.get("base_price_money"))
        gross = _cents(line.get("gross_sales_money"))
        total = _cents(line.get("total_money"))
        if gross is None:
            gross = (base_price * quantity) if base_price is not None else (total or 0)
        if total is None:
            total = gross

        items.append(
            NormalizedOrderItem(
                tenant_id=tenant_id,
                location_id=location_id,
                order_id=order_id,
                # Square usually supplies a uid; index is the deterministic
                # fallback so the primary key stays stable across re-parses.
                line_uid=str(line.get("uid") or f"idx-{index}"),
                item_key=item_key(catalog_id, name, variation),
                catalog_object_id=catalog_id,
                item_name=name,
                variation_name=variation,
                category=categories.get(name.lower(), DEFAULT_CATEGORY),
                quantity=quantity,
                gross_sales_cents=gross,
                total_money_cents=total,
                created_at_local=created_at_local,
                state=state,
            )
        )

    return items
