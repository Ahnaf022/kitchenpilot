"""Bucket boundary correctness.

Buckets are half-open [start, start+15m) in LOCATION-LOCAL time. The cases that
actually bite: exact edges, the seconds just before an edge, midnight, and the
UTC-to-local conversion (an evening order in Denver lands on the *previous*
local day from its UTC timestamp).
"""

from __future__ import annotations

from datetime import date

from kitchenpilot.transform.calendar import build_calendar
from tests.helpers import (
    LOCATION,
    TENANT,
    backends,
    new_store,
    normalized,
    square_order,
)


def _build(store, states=("COMPLETED", "OPEN")) -> list[dict]:
    store.build_buckets(tenant_id=TENANT, location_id=LOCATION, include_states=states)
    return store.fetch_buckets(tenant_id=TENANT, location_id=LOCATION)


def _at(rows: list[dict], stamp: str) -> dict:
    for row in rows:
        if str(row["bucket_start"]) == stamp:
            return row
    raise AssertionError(f"no bucket at {stamp}; have {[str(r['bucket_start']) for r in rows][:5]}")


def test_orders_on_bucket_edges_land_in_the_right_bucket() -> None:
    """2025-01-15 is MST (UTC-7). Local 17:00 == 2025-01-16T00:00:00Z."""
    cases = [
        ("EDGE-1700", "2025-01-16T00:00:00.000Z", "2025-01-15 17:00:00"),  # exact edge
        ("EDGE-1714", "2025-01-16T00:14:59.000Z", "2025-01-15 17:00:00"),  # 1s before edge
        ("EDGE-1715", "2025-01-16T00:15:00.000Z", "2025-01-15 17:15:00"),  # exact edge
        ("EDGE-1729", "2025-01-16T00:29:59.999Z", "2025-01-15 17:15:00"),  # 1ms before edge
        ("EDGE-1730", "2025-01-16T00:30:00.000Z", "2025-01-15 17:30:00"),  # exact edge
        ("EDGE-1744", "2025-01-16T00:44:59.000Z", "2025-01-15 17:30:00"),
        ("EDGE-1745", "2025-01-16T00:45:00.000Z", "2025-01-15 17:45:00"),
    ]
    for backend in backends():
        with new_store(backend) as store:
            store.upsert_orders(
                normalized(*[square_order(oid, ts) for oid, ts, _ in cases])
            )
            rows = _build(store)
            for oid, _, expected in cases:
                bucket = _at(rows, expected)
                assert bucket["order_count"] >= 1, f"{backend}: {oid} missing from {expected}"

            # Every bucket that should hold exactly one order holds exactly one.
            for expected, count in {
                "2025-01-15 17:00:00": 2,
                "2025-01-15 17:15:00": 2,
                "2025-01-15 17:30:00": 2,
                "2025-01-15 17:45:00": 1,
            }.items():
                actual = _at(rows, expected)["order_count"]
                assert actual == count, f"{backend}: {expected} had {actual}, expected {count}"


def test_bucket_interval_is_half_open() -> None:
    """An order at exactly bucket_end belongs to the NEXT bucket, never both."""
    for backend in backends():
        with new_store(backend) as store:
            store.upsert_orders(
                normalized(
                    square_order("HALF-A", "2025-01-16T00:14:59.999Z"),
                    square_order("HALF-B", "2025-01-16T00:15:00.000Z"),
                )
            )
            rows = _build(store)
            assert _at(rows, "2025-01-15 17:00:00")["order_count"] == 1, backend
            assert _at(rows, "2025-01-15 17:15:00")["order_count"] == 1, backend
            total = sum(r["order_count"] for r in rows)
            assert total == 2, f"{backend}: order double-counted, total {total}"


def test_midnight_boundary_splits_days() -> None:
    for backend in backends():
        with new_store(backend) as store:
            store.upsert_orders(
                normalized(
                    # local 2025-01-15 23:59:59 -> UTC 06:59:59 on the 16th
                    square_order("MID-A", "2025-01-16T06:59:59.000Z"),
                    # local 2025-01-16 00:00:00 -> UTC 07:00:00 on the 16th
                    square_order("MID-B", "2025-01-16T07:00:00.000Z"),
                )
            )
            rows = _build(store)
            assert _at(rows, "2025-01-15 23:45:00")["order_count"] == 1, backend
            assert _at(rows, "2025-01-16 00:00:00")["order_count"] == 1, backend
            assert str(_at(rows, "2025-01-15 23:45:00")["cal_date"]) == "2025-01-15", backend
            assert str(_at(rows, "2025-01-16 00:00:00")["cal_date"]) == "2025-01-16", backend


def test_bucketing_uses_local_time_not_utc() -> None:
    """The regression this guards: a 19:30 Denver order is 02:30 UTC the NEXT day.

    Bucketing on the UTC timestamp would file it under 2025-01-15 02:30 — wrong
    day, wrong day-of-week, wrong hour-of-day, seven hours of feature drift.
    """
    for backend in backends():
        with new_store(backend) as store:
            store.upsert_orders(normalized(square_order("TZ-1", "2025-01-15T02:30:00.000Z")))
            rows = _build(store)
            bucket = _at(rows, "2025-01-14 19:30:00")
            assert bucket["order_count"] == 1, backend
            assert bucket["hour_of_day"] == 19, f"{backend}: hour {bucket['hour_of_day']}"
            assert bucket["day_of_week"] == 1, f"{backend}: 2025-01-14 is a Tuesday (dow 1)"
            assert bucket["slot_of_day"] == 78, f"{backend}: slot {bucket['slot_of_day']}"


def test_spine_is_dense_including_zero_buckets() -> None:
    """A single order still produces a full day of 96 buckets, 95 of them zero."""
    for backend in backends():
        with new_store(backend) as store:
            store.upsert_orders(normalized(square_order("ONE", "2025-01-16T00:00:00.000Z")))
            rows = _build(store)
            assert len(rows) == 96, f"{backend}: {len(rows)} buckets, expected 96"
            zeros = sum(1 for r in rows if r["order_count"] == 0)
            assert zeros == 95, f"{backend}: {zeros} zero buckets, expected 95"


def test_canceled_orders_excluded_by_default() -> None:
    for backend in backends():
        with new_store(backend) as store:
            store.upsert_orders(
                normalized(
                    square_order("OK", "2025-01-16T00:05:00.000Z", total_cents=2000),
                    square_order(
                        "NOPE", "2025-01-16T00:06:00.000Z", state="CANCELED", total_cents=5000
                    ),
                )
            )
            rows = _build(store)
            bucket = _at(rows, "2025-01-15 17:00:00")
            assert bucket["order_count"] == 1, f"{backend}: canceled order counted as volume"
            assert bucket["revenue_cents"] == 2000, f"{backend}: canceled revenue included"

            rows = _build(store, states=("COMPLETED", "OPEN", "CANCELED"))
            bucket = _at(rows, "2025-01-15 17:00:00")
            assert bucket["order_count"] == 2, f"{backend}: --include-canceled had no effect"


def test_revenue_and_items_aggregate_within_a_bucket() -> None:
    for backend in backends():
        with new_store(backend) as store:
            store.upsert_orders(
                normalized(
                    square_order("A", "2025-01-16T00:01:00.000Z", total_cents=1500, quantity=2),
                    square_order("B", "2025-01-16T00:09:00.000Z", total_cents=2750, quantity=3),
                    square_order("C", "2025-01-16T00:14:00.000Z", total_cents=1000, quantity=1),
                )
            )
            bucket = _at(_build(store), "2025-01-15 17:00:00")
            assert bucket["order_count"] == 3, backend
            assert bucket["revenue_cents"] == 5250, f"{backend}: {bucket['revenue_cents']}"
            assert bucket["item_count"] == 6, f"{backend}: {bucket['item_count']}"


def test_rolling_columns_exclude_the_current_bucket() -> None:
    """No label leakage: a spike today must not appear in today's own average."""
    for backend in backends():
        with new_store(backend) as store:
            orders = [square_order("D1-1", "2025-01-16T00:00:00.000Z")]  # 1 order, 1/15 17:00
            orders += [
                square_order(f"D2-{i}", "2025-01-17T00:00:00.000Z")  # 50 orders, 1/16 17:00
                for i in range(50)
            ]
            store.upsert_orders(normalized(*orders))
            rows = _build(store)

            day1 = _at(rows, "2025-01-15 17:00:00")
            day2 = _at(rows, "2025-01-16 17:00:00")

            assert day1["order_count"] == 1 and day2["order_count"] == 50, backend
            assert day1["roll7_same_slot_avg"] is None, (
                f"{backend}: first row should have no history, got {day1['roll7_same_slot_avg']}"
            )
            assert day2["roll7_same_slot_avg"] == 1.0, (
                f"{backend}: current bucket leaked into its own average "
                f"({day2['roll7_same_slot_avg']}, expected 1.0)"
            )


def test_is_open_reflects_business_hours() -> None:
    """2025-01-15 is a Wednesday: service 11:00-21:00 local."""
    for backend in backends():
        with new_store(backend) as store:
            store.upsert_orders(normalized(square_order("W", "2025-01-16T00:00:00.000Z")))
            rows = _build(store)
            expectations = {
                "2025-01-15 10:45:00": False,
                "2025-01-15 11:00:00": True,
                "2025-01-15 20:45:00": True,
                "2025-01-15 21:00:00": False,
                "2025-01-15 03:00:00": False,
            }
            for stamp, expected in expectations.items():
                actual = bool(_at(rows, stamp)["is_open"])
                assert actual is expected, f"{backend}: {stamp} is_open={actual}"


def test_calendar_flags_reach_the_buckets() -> None:
    for backend in backends():
        with new_store(backend) as store:
            store.upsert_orders(normalized(square_order("V", "2025-02-15T01:00:00.000Z")))
            store.upsert_calendar_days(
                tenant_id=TENANT,
                location_id=LOCATION,
                rows=build_calendar(
                    date(2025, 2, 14),
                    date(2025, 2, 14),
                    subdivision="UT",
                    local_events={date(2025, 2, 14): "Downtown winter market"},
                ),
            )
            bucket = _at(_build(store), "2025-02-14 18:00:00")
            assert bool(bucket["is_holiday"]), f"{backend}: Valentine's Day not flagged"
            assert bucket["holiday_name"] == "Valentine's Day", f"{backend}: {bucket}"
            assert bool(bucket["is_local_event"]), f"{backend}: local event not flagged"
            assert bucket["local_event_name"] == "Downtown winter market", backend
