"""Menu definition: categories, shares, and the rush-bias parameter.

Square's Orders API returns line item names but NOT categories — those live in
the Catalog API. Until a catalog sync exists, `data/menu.json` is the mapping
from item name to category, and it doubles as the synthetic seeder's menu.

Everything here degrades safely: an unknown item lands in category "other"
rather than being dropped, so a menu change never silently loses sales.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

DEFAULT_CATEGORY = "other"


@dataclass(frozen=True, slots=True)
class MenuItem:
    name: str
    category: str
    price_cents: int
    base_share: float
    rush_bias: float


@dataclass(frozen=True, slots=True)
class CategorySpec:
    name: str
    units_per_order: float
    attach_rate: float


@dataclass(frozen=True, slots=True)
class Menu:
    items: tuple[MenuItem, ...]
    categories: tuple[CategorySpec, ...]

    def by_category(self, category: str) -> list[MenuItem]:
        return [i for i in self.items if i.category == category]

    def category_map(self) -> dict[str, str]:
        """Lowercased item name -> category, for tagging live Square line items."""
        return {i.name.lower(): i.category for i in self.items}

    def category_spec(self, name: str) -> CategorySpec | None:
        for spec in self.categories:
            if spec.name == name:
                return spec
        return None


def slugify(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.strip().lower()).strip("-") or "unknown"


def item_key(
    catalog_object_id: str | None, name: str, variation_name: str | None
) -> str:
    """Stable identity for a menu item across renames.

    Square's catalog_object_id is the right key when present. Ad-hoc and custom
    line items have none, so fall back to a slug of name|variation — stable
    enough for mix analysis, and the best available.
    """
    if catalog_object_id:
        return catalog_object_id
    base = slugify(name)
    if variation_name and variation_name.strip().lower() not in {"", "regular", "default"}:
        return f"{base}--{slugify(variation_name)}"
    return base


def load_menu(path: str | Path | None) -> Menu:
    """Load data/menu.json. Returns an empty menu if absent — the pipeline then
    tags everything as `other` rather than failing."""
    if not path:
        return Menu(items=(), categories=())
    file = Path(path)
    if not file.exists():
        log.info("no menu file at %s; item categories will default to %r", file, DEFAULT_CATEGORY)
        return Menu(items=(), categories=())

    raw = json.loads(file.read_text())

    categories = tuple(
        CategorySpec(
            name=name,
            units_per_order=float(spec.get("units_per_order", 1.0)),
            attach_rate=float(spec.get("attach_rate", 1.0)),
        )
        for name, spec in (raw.get("categories") or {}).items()
        if not name.startswith("_")
    )

    items = tuple(
        MenuItem(
            name=str(entry["name"]),
            category=str(entry.get("category", DEFAULT_CATEGORY)),
            price_cents=int(entry.get("price_cents", 0)),
            base_share=float(entry.get("base_share", 0.0)),
            rush_bias=float(entry.get("rush_bias", 1.0)),
        )
        for entry in (raw.get("items") or [])
        if isinstance(entry, dict) and entry.get("name")
    )

    log.info("loaded %d menu items across %d categories", len(items), len(categories))
    return Menu(items=items, categories=categories)


def normalized_shares(items: list[MenuItem], *, band_strength: float = 0.0) -> list[float]:
    """Shares within one category, tilted by rush intensity.

    `band_strength` is -1 (quiet), 0 (normal) or +1 (slammed). Each item's share
    is scaled by rush_bias ** band_strength, then renormalized — so under
    pressure the fast items gain share and the fussy ones lose it, which is
    exactly the effect item_mix_profile exists to measure.
    """
    if not items:
        return []
    weights = [max(i.base_share, 0.0) * (i.rush_bias ** band_strength) for i in items]
    total = sum(weights)
    if total <= 0:
        return [1.0 / len(items)] * len(items)
    return [w / total for w in weights]
