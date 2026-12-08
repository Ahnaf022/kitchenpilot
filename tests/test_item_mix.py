"""Item-level ingestion and the rush mix profile.

The property that matters most here is the last test: mix must actually shift
between volume bands. If it does not, the feature is measuring nothing.
"""

from __future__ import annotations

from datetime import date, timedelta

from kitchenpilot.transform.items import reparse_items
from kitchenpilot.transform.menu import Menu, MenuItem, item_key, load_menu, normalized_shares
from tests.helpers import (
    LOCATION,
    TENANT,
    backends,
    new_store,
    normalized,
    square_order,
)

TEST_MENU = Menu(
    items=(
        MenuItem("Classic Smash", "burger", 1150, 0.5, 1.3),
        MenuItem("Truffle Burger", "burger", 1795, 0.5, 0.7),
        MenuItem("Fries", "side", 450, 1.0, 1.1),
    ),
    categories=(),
)


def _ingest(store, raw_orders: list[dict]) -> None:
    store.upsert_orders(normalized(*raw_orders))
    reparse_items(store, tenant_id=TENANT, location_id=LOCATION, menu=TEST_MENU)
    store.rebuild_menu_items(tenant_id=TENANT, location_id=LOCATION)


def _build_all(store) -> None:
    store.build_buckets(tenant_id=TENANT, location_id=LOCATION)
    store.build_item_buckets(tenant_id=TENANT, location_id=LOCATION)
    store.build_item_mix(tenant_id=TENANT, location_id=LOCATION)


# --- parsing --------------------------------------------------------------

def test_item_key_is_stable_and_prefers_catalog_id() -> None:
    assert item_key("CAT-123", "Classic Smash", "Regular") == "CAT-123"
    assert item_key(None, "Classic Smash", "Regular") == "classic-smash"
    assert item_key(None, "Classic Smash", None) == "classic-smash"
    # A real variation differentiates; "Regular"/"Default" do not.
    assert item_key(None, "Fries", "Large") == "fries--large"
    # Renaming with the same catalog id keeps the key.
    assert item_key("CAT-123", "Smash Classic", "Regular") == "CAT-123"


def test_items_parse_from_stored_payloads_without_touching_square() -> None:
    """The whole point of keeping raw_payload: item history with no re-backfill."""
    for backend in backends():
        with new_store(backend) as store:
            _ingest(store, [
                square_order("O1", "2025-01-16T00:05:00.000Z",
                             items=[("Classic Smash", 2, 1150), ("Fries", 1, 450)]),
            ])
            assert store.raw_order_item_count(tenant_id=TENANT, location_id=LOCATION) == 2, backend

            order = store.get_order(tenant_id=TENANT, location_id=LOCATION, order_id="O1")
            assert order["item_count"] == 3, f"{backend}: order item_count {order['item_count']}"
            assert order["total_amount_cents"] == 2750, backend


def test_reparse_is_idempotent() -> None:
    for backend in backends():
        with new_store(backend) as store:
            orders = [square_order("O1", "2025-01-16T00:05:00.000Z",
                                   items=[("Classic Smash", 1, 1150), ("Fries", 1, 450)])]
            _ingest(store, orders)
            first = store.raw_order_item_count(tenant_id=TENANT, location_id=LOCATION)

            reparse_items(store, tenant_id=TENANT, location_id=LOCATION, menu=TEST_MENU)
            second = store.raw_order_item_count(tenant_id=TENANT, location_id=LOCATION)

            assert first == 2, f"{backend}: expected 2 item rows, got {first}"
            assert second == first, f"{backend}: re-parse changed count {first} -> {second}"


def test_categories_come_from_the_menu_and_unknowns_are_kept() -> None:
    for backend in backends():
        with new_store(backend) as store:
            _ingest(store, [
                square_order("O1", "2025-01-16T00:05:00.000Z",
                             items=[("Classic Smash", 1, 1150), ("Mystery Item", 1, 900)]),
            ])
            store.build_buckets(tenant_id=TENANT, location_id=LOCATION)
            store.build_item_buckets(tenant_id=TENANT, location_id=LOCATION)
            rows = {
                r["item_key"]: r
                for r in _menu_rows(store)
            }
            assert rows["CAT-CLASSIC-SMASH"]["category"] == "burger", backend
            # Unknown items must be kept as 'other', never silently dropped.
            assert rows["CAT-MYSTERY-ITEM"]["category"] == "other", backend


# --- aggregation ----------------------------------------------------------

def test_item_buckets_are_sparse_and_reconcile() -> None:
    for backend in backends():
        with new_store(backend) as store:
            _ingest(store, [
                square_order("O1", "2025-01-16T00:05:00.000Z",
                             items=[("Classic Smash", 2, 1150)]),
                square_order("O2", "2025-01-16T00:07:00.000Z",
                             items=[("Classic Smash", 1, 1150), ("Fries", 3, 450)]),
            ])
            _build_all(store)

            rows = store.fetch_buckets(tenant_id=TENANT, location_id=LOCATION)
            assert len(rows) == 96, f"{backend}: volume grid should stay dense, got {len(rows)}"

            item_rows = _item_bucket_rows(store)
            # Sparse: 1 bucket x 2 distinct items, not 96 x 2.
            assert len(item_rows) == 2, f"{backend}: {len(item_rows)} item bucket rows"

            by_key = {r["item_key"]: r for r in item_rows}
            smash = by_key["CAT-CLASSIC-SMASH"]
            fries = by_key["CAT-FRIES"]
            assert smash["quantity"] == 3, f"{backend}: smash qty {smash['quantity']}"
            assert smash["orders_with_item"] == 2, backend
            assert fries["quantity"] == 3 and fries["orders_with_item"] == 1, backend
            assert smash["revenue_cents"] == 3450, f"{backend}: {smash['revenue_cents']}"


def test_canceled_orders_stay_out_of_item_mix() -> None:
    for backend in backends():
        with new_store(backend) as store:
            _ingest(store, [
                square_order("OK", "2025-01-16T00:05:00.000Z",
                             items=[("Classic Smash", 1, 1150)]),
                square_order("VOID", "2025-01-16T00:06:00.000Z", state="CANCELED",
                             items=[("Truffle Burger", 5, 1795)]),
            ])
            _build_all(store)
            keys = {r["item_key"] for r in _item_bucket_rows(store)}
            assert "CAT-TRUFFLE-BURGER" not in keys, f"{backend}: canceled items counted"


def test_shares_sum_to_one_within_each_context() -> None:
    for backend in backends():
        with new_store(backend) as store:
            orders = []
            for day in range(1, 20):
                stamp = f"2025-01-{day:02d}T02:05:00.000Z"   # 19:05 local, dinner
                orders.append(square_order(
                    f"D{day}", stamp,
                    items=[("Classic Smash", 1, 1150), ("Fries", 2, 450)],
                ))
            _ingest(store, orders)
            _build_all(store)

            contexts: dict[tuple, float] = {}
            for row in _mix_rows(store):
                key = (row["day_of_week"], row["daypart"], row["volume_band"])
                contexts[key] = contexts.get(key, 0.0) + (row["share_of_quantity"] or 0.0)

            assert contexts, f"{backend}: no mix profile rows produced"
            for key, total in contexts.items():
                assert abs(total - 1.0) < 1e-9, f"{backend}: shares for {key} sum to {total}"


def test_qty_per_order_turns_into_a_prep_quantity() -> None:
    """2 fries per order over 10 identical orders must read as 2.0 per order."""
    for backend in backends():
        with new_store(backend) as store:
            orders = [
                square_order(f"P{i}", f"2025-01-{i + 1:02d}T02:05:00.000Z",
                             items=[("Classic Smash", 1, 1150), ("Fries", 2, 450)])
                for i in range(10)
            ]
            _ingest(store, orders)
            _build_all(store)

            rows = _mix_rows(store)
            fries = [r for r in rows if r["item_key"] == "CAT-FRIES"]
            assert fries, f"{backend}: fries missing from the profile"
            for row in fries:
                assert abs(row["qty_per_order"] - 2.0) < 1e-9, (
                    f"{backend}: qty_per_order {row['qty_per_order']}, expected 2.0"
                )
                assert abs(row["attach_rate"] - 1.0) < 1e-9, (
                    f"{backend}: attach_rate {row['attach_rate']}, expected 1.0"
                )


# --- the property the feature exists for ----------------------------------

def test_mix_shifts_between_volume_bands() -> None:
    """Quiet buckets skew Truffle; slammed buckets skew Classic Smash.

    If this fails, the profile is averaging the rush effect away and the whole
    conditioning on volume_band is pointless.
    """
    # 16 consecutive Fridays so every bucket shares one (day_of_week, daypart)
    # context and the terciles are taken over a meaningful sample.
    fridays = [date(2025, 1, 3) + timedelta(weeks=w) for w in range(16)]

    for backend in backends():
        with new_store(backend) as store:
            orders: list[dict] = []
            counter = 0
            for index, day in enumerate(fridays):
                # Quiet Fridays: one order, Truffle.
                # Busy Fridays: eight orders, Classic Smash.
                if index % 2:
                    recipe, count = [("Classic Smash", 1, 1150)], 8
                else:
                    recipe, count = [("Truffle Burger", 1, 1795)], 1
                # 02:0X UTC on the following calendar day = 19:0X local Friday.
                utc_day = day + timedelta(days=1)
                for _ in range(count):
                    counter += 1
                    stamp = f"{utc_day.isoformat()}T02:0{counter % 10}:00.000Z"
                    orders.append(square_order(f"B{counter}", stamp, items=recipe))
            _ingest(store, orders)
            _build_all(store)

            rows = _mix_rows(store)
            bands: dict[str, dict[str, float]] = {}
            for row in rows:
                bands.setdefault(row["volume_band"], {})[row["item_key"]] = row[
                    "share_of_quantity"
                ]

            # Compare the quietest and busiest bands that actually exist. With
            # only two distinct order counts there is no meaningful bottom
            # third, so CUME_DIST puts the quiet buckets in 'mid' — correct, and
            # the shift must still show up.
            order = [b for b in ("low", "mid", "high") if b in bands]
            assert len(order) >= 2, f"{backend}: only one band produced: {sorted(bands)}"
            quiet, busy = order[0], order[-1]

            smash_quiet = bands[quiet].get("CAT-CLASSIC-SMASH", 0.0)
            smash_busy = bands[busy].get("CAT-CLASSIC-SMASH", 0.0)
            assert smash_busy > smash_quiet, (
                f"{backend}: Classic Smash share did not rise with volume "
                f"({quiet}={smash_quiet:.2f}, {busy}={smash_busy:.2f})"
            )

            truffle_quiet = bands[quiet].get("CAT-TRUFFLE-BURGER", 0.0)
            truffle_busy = bands[busy].get("CAT-TRUFFLE-BURGER", 0.0)
            assert truffle_busy < truffle_quiet, (
                f"{backend}: Truffle share did not fall with volume "
                f"({quiet}={truffle_quiet:.2f}, {busy}={truffle_busy:.2f})"
            )


def test_band_thresholds_map_a_predicted_count_back_to_a_band() -> None:
    for backend in backends():
        with new_store(backend) as store:
            orders = []
            counter = 0
            for day in range(1, 22):
                for _ in range(day % 5 + 1):
                    counter += 1
                    orders.append(square_order(
                        f"T{counter}", f"2025-01-{day:02d}T02:0{counter % 10}:00.000Z",
                        items=[("Classic Smash", 1, 1150)],
                    ))
            _ingest(store, orders)
            _build_all(store)

            thresholds = store.band_thresholds(tenant_id=TENANT, location_id=LOCATION)
            assert thresholds, f"{backend}: no thresholds written"
            for t in thresholds:
                assert t["min_orders"] <= t["max_orders"], f"{backend}: {t}"
                assert t["n_buckets"] > 0, f"{backend}: {t}"

            # Bands within one context must be CONTIGUOUS, not overlapping.
            # Overlapping ranges make a predicted order count ambiguous, which
            # would leave the mix profile usable only in hindsight.
            contexts: dict[tuple, list[dict]] = {}
            for t in thresholds:
                if t["volume_band"] == "idle":
                    continue
                contexts.setdefault((t["day_of_week"], t["daypart"]), []).append(t)

            for key, bands in contexts.items():
                bands.sort(key=lambda b: b["min_orders"])
                for earlier, later in zip(bands, bands[1:], strict=False):
                    assert earlier["max_orders"] < later["min_orders"], (
                        f"{backend}: bands overlap in {key}: "
                        f"{earlier['volume_band']} {earlier['min_orders']}-"
                        f"{earlier['max_orders']} vs {later['volume_band']} "
                        f"{later['min_orders']}-{later['max_orders']}"
                    )


# --- menu helpers ---------------------------------------------------------

def test_rush_bias_tilts_shares_the_right_way() -> None:
    items = [
        MenuItem("Fast", "burger", 1000, 0.5, 1.5),
        MenuItem("Fussy", "burger", 1800, 0.5, 0.6),
    ]
    quiet = normalized_shares(items, band_strength=-1.0)
    normal = normalized_shares(items, band_strength=0.0)
    slammed = normalized_shares(items, band_strength=1.0)

    assert abs(sum(normal) - 1.0) < 1e-9
    assert abs(normal[0] - 0.5) < 1e-9, "no tilt at band_strength 0"
    assert slammed[0] > normal[0] > quiet[0], (
        f"fast item share should rise with pressure: {quiet[0]:.2f} "
        f"{normal[0]:.2f} {slammed[0]:.2f}"
    )


def test_example_menu_file_loads() -> None:
    menu = load_menu("data/menu.example.json")
    assert menu.items, "shipped example menu should parse"
    assert {i.category for i in menu.items} >= {"burger", "side", "drink"}
    assert menu.category_spec("burger") is not None
    # Comment keys must not become categories.
    assert all(not c.name.startswith("_") for c in menu.categories)


# --- small query helpers --------------------------------------------------

def _rows(store, sql: str) -> list[dict]:
    cur = store.con.execute(sql, [TENANT, LOCATION] if _is_duckdb(store) else (TENANT, LOCATION))
    names = [c[0] for c in cur.description]
    return [dict(zip(names, row, strict=True)) for row in cur.fetchall()]


def _is_duckdb(store) -> bool:
    return type(store).__name__ == "DuckDBOrderStore"


def _menu_rows(store) -> list[dict]:
    return _rows(store, "SELECT * FROM menu_items WHERE tenant_id = ? AND location_id = ?")


def _item_bucket_rows(store) -> list[dict]:
    return _rows(store, "SELECT * FROM item_buckets WHERE tenant_id = ? AND location_id = ?")


def _mix_rows(store) -> list[dict]:
    return _rows(store, "SELECT * FROM item_mix_profile WHERE tenant_id = ? AND location_id = ?")
