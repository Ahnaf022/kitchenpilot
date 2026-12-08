"""Idempotency: running the backfill twice must not change the row count.

Each test loops over every available storage backend so the same assertions
cover DuckDB and SQLite wherever both are installed.
"""

from __future__ import annotations

from datetime import UTC, datetime

from kitchenpilot.backfill import run_backfill
from tests.helpers import (
    LOCATION,
    TENANT,
    TZ,
    FakeSquareClient,
    backends,
    new_store,
    normalized,
    square_order,
)

WINDOW_START = datetime(2025, 1, 1, tzinfo=UTC)
WINDOW_END = datetime(2025, 4, 1, tzinfo=UTC)


def _sample_orders() -> list[dict]:
    """Spread across three months so multiple windows and pages are exercised."""
    orders = []
    for month in (1, 2, 3):
        for day in (3, 11, 19, 27):
            for hour in (18, 19):
                oid = f"ORD-{month:02d}{day:02d}{hour:02d}"
                orders.append(
                    square_order(oid, f"2025-{month:02d}-{day:02d}T{hour:02d}:20:00.000Z")
                )
    return orders


def _run(store, client) -> None:
    run_backfill(
        client=client,
        store=store,
        tenant_id=TENANT,
        location_id=LOCATION,
        location_tz=TZ,
        start=WINDOW_START,
        end=WINDOW_END,
        page_limit=5,
        resume=False,
    )


def test_backfill_twice_leaves_row_count_unchanged() -> None:
    for backend in backends():
        with new_store(backend) as store:
            orders = _sample_orders()

            _run(store, FakeSquareClient(orders, page_size=5))
            first = store.raw_order_count(tenant_id=TENANT, location_id=LOCATION)

            _run(store, FakeSquareClient(orders, page_size=5))
            second = store.raw_order_count(tenant_id=TENANT, location_id=LOCATION)

            assert first == len(orders), f"{backend}: expected {len(orders)} rows, got {first}"
            assert second == first, f"{backend}: row count changed on replay {first} -> {second}"


def test_resume_skips_completed_windows() -> None:
    for backend in backends():
        with new_store(backend) as store:
            client = FakeSquareClient(_sample_orders(), page_size=5)
            _run(store, client)

            second = FakeSquareClient(_sample_orders(), page_size=5)
            result = run_backfill(
                client=second,
                store=store,
                tenant_id=TENANT,
                location_id=LOCATION,
                location_tz=TZ,
                start=WINDOW_START,
                end=WINDOW_END,
                page_limit=5,
                resume=True,
            )

            assert result.windows_skipped == 3, f"{backend}: {result.windows_skipped} skipped"
            assert second.calls == 0, f"{backend}: resumed run still hit the API"


def test_duplicate_orders_within_one_batch_collapse() -> None:
    """Square can hand back the same order twice; one upsert must not explode."""
    for backend in backends():
        with new_store(backend) as store:
            dupe = square_order("ORD-DUPE", "2025-02-14T18:30:00.000Z")
            store.upsert_orders(normalized(dupe, dupe, dupe))
            assert store.raw_order_count(tenant_id=TENANT, location_id=LOCATION) == 1, backend


def test_higher_version_wins_and_stale_replay_does_not_revert() -> None:
    for backend in backends():
        with new_store(backend) as store:
            v1 = square_order("ORD-V", "2025-02-14T18:30:00.000Z", total_cents=1000, version=1)
            v2 = square_order("ORD-V", "2025-02-14T18:30:00.000Z", total_cents=9999, version=2)

            store.upsert_orders(normalized(v1))
            store.upsert_orders(normalized(v2))
            store.upsert_orders(normalized(v1))  # stale replay

            rows = store.raw_order_count(tenant_id=TENANT, location_id=LOCATION)
            order = store.get_order(
                tenant_id=TENANT, location_id=LOCATION, order_id="ORD-V"
            )
            assert rows == 1, f"{backend}: expected 1 row, got {rows}"
            assert order is not None and order["total_amount_cents"] == 9999, (
                f"{backend}: stale replay reverted the row to {order}"
            )
            assert order["version"] == 2, f"{backend}: version went backwards"


def test_failed_window_is_recorded_and_others_still_load() -> None:
    """One rate-limited month must not abandon the rest of a two-year backfill."""
    for backend in backends():
        with new_store(backend) as store:
            client = FakeSquareClient(_sample_orders(), page_size=100)
            client.fail_on_call = 1  # kill the very first window

            result = run_backfill(
                client=client,
                store=store,
                tenant_id=TENANT,
                location_id=LOCATION,
                location_tz=TZ,
                start=WINDOW_START,
                end=WINDOW_END,
                page_limit=100,
                resume=False,
            )

            assert result.windows_failed == 1, f"{backend}: {result.windows_failed} failed"
            assert result.windows_completed == 2, f"{backend}: {result.windows_completed} done"
            assert store.raw_order_count(tenant_id=TENANT, location_id=LOCATION) == 16, backend

            # Rerunning with resume=True retries only the failed window.
            retry = FakeSquareClient(_sample_orders(), page_size=100)
            run_backfill(
                client=retry,
                store=store,
                tenant_id=TENANT,
                location_id=LOCATION,
                location_tz=TZ,
                start=WINDOW_START,
                end=WINDOW_END,
                page_limit=100,
                resume=True,
            )
            assert store.raw_order_count(tenant_id=TENANT, location_id=LOCATION) == 24, backend


def test_paging_reaches_every_order() -> None:
    for backend in backends():
        with new_store(backend) as store:
            orders = _sample_orders()
            client = FakeSquareClient(orders, page_size=2)  # forces many pages
            _run(store, client)
            count = store.raw_order_count(tenant_id=TENANT, location_id=LOCATION)
            assert count == len(orders), f"{backend}: paged {count} of {len(orders)}"
            # 8 orders per month window at 2 per page = 4 calls x 3 windows.
            assert client.calls == 12, f"{backend}: {client.calls} API calls, expected 12"
