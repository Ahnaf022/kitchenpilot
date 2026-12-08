"""KitchenPilot CLI (argparse — no CLI framework dependency).

    kp init                 create schema + register the location and its hours
    kp seed --years 2       load synthetic history (no Square credentials needed)
    kp backfill             pull real history from the Square Orders API
    kp bucket               rebuild volume_buckets from raw_orders
    kp stats                row counts, date range, orders/day min/max/mean
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from kitchenpilot.backfill import run_backfill
from kitchenpilot.config import ConfigError, Settings, load_settings
from kitchenpilot.seed import BUSINESS_HOURS_ROWS, generate_orders, resolve_menu_path
from kitchenpilot.square.orders import default_backfill_range, normalize_order
from kitchenpilot.storage import available_backends, open_store
from kitchenpilot.transform.calendar import build_calendar, load_local_events
from kitchenpilot.transform.items import reparse_items
from kitchenpilot.transform.menu import load_menu

DEFAULT_LOCAL_EVENTS = Path("data/local_events.json")
SEED_BATCH = 2000

DAYPARTS = ("morning", "lunch", "afternoon", "dinner", "late")
BANDS = ("low", "mid", "high")
DOW_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


# --- helpers --------------------------------------------------------------

def _configure_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )


def _fail(message: str) -> None:
    print(f"error: {message}", file=sys.stderr)
    raise SystemExit(2)


def _settings(require_token: bool = False) -> Settings:
    try:
        return load_settings(require_square_token=require_token)
    except ConfigError as exc:
        _fail(str(exc))
        raise  # unreachable; keeps type checkers happy


def _location(settings: Settings) -> str:
    if not settings.tenant.location_id:
        _fail(
            "KP_LOCATION_ID is not set. Any string works for synthetic data "
            "(e.g. KP_LOCATION_ID=LSIM0001); use the real Square location ID to backfill."
        )
    return settings.tenant.location_id


def _register_location(store, settings: Settings, location_id: str) -> None:
    store.upsert_location(
        tenant_id=settings.tenant.tenant_id,
        location_id=location_id,
        timezone=settings.tenant.location_tz,
        display_name="Cooks Underground",
        subdivision="UT",
    )
    store.set_business_hours(
        tenant_id=settings.tenant.tenant_id,
        location_id=location_id,
        hours=BUSINESS_HOURS_ROWS,
    )


# --- commands -------------------------------------------------------------

def cmd_init(args: argparse.Namespace) -> None:
    settings = _settings()
    location_id = _location(settings)
    with open_store(settings.db_path, args.backend) as store:
        store.migrate()
        store.upsert_location(
            tenant_id=settings.tenant.tenant_id,
            location_id=location_id,
            timezone=settings.tenant.location_tz,
            display_name=args.display_name,
            subdivision=args.subdivision,
        )
        store.set_business_hours(
            tenant_id=settings.tenant.tenant_id,
            location_id=location_id,
            hours=BUSINESS_HOURS_ROWS,
        )
    print(f"Initialized {settings.db_path}")


def cmd_seed(args: argparse.Namespace) -> None:
    settings = _settings()
    location_id = _location(settings)
    end = datetime.now(UTC).date()
    start = end - timedelta(days=int(365 * args.years))

    with open_store(settings.db_path, args.backend) as store:
        store.migrate()
        _register_location(store, settings, location_id)

        batch: list = []
        total = 0
        for raw in generate_orders(
            start=start,
            end=end,
            location_id=location_id,
            timezone=settings.tenant.location_tz,
            seed=args.seed,
        ):
            batch.append(
                normalize_order(
                    raw,
                    tenant_id=settings.tenant.tenant_id,
                    location_tz=settings.tenant.location_tz,
                )
            )
            if len(batch) >= SEED_BATCH:
                total += store.upsert_orders(batch)
                batch = []
        if batch:
            total += store.upsert_orders(batch)

    print(f"Seeded {total:,} synthetic orders from {start} to {end}")


def cmd_backfill(args: argparse.Namespace) -> None:
    from kitchenpilot.square.client import SquareClient

    settings = _settings(require_token=True)
    location_id = _location(settings)

    default_start, default_end = default_backfill_range()
    start_dt = (
        datetime.fromisoformat(args.start).replace(tzinfo=UTC) if args.start else default_start
    )
    end_dt = datetime.fromisoformat(args.end).replace(tzinfo=UTC) if args.end else default_end

    print(f"Backfilling {location_id} from {start_dt.date()} to {end_dt.date()}")
    print(f"Square env: {settings.square.environment} ({settings.square.base_url})")

    with open_store(settings.db_path, args.backend) as store:
        store.migrate()
        store.upsert_location(
            tenant_id=settings.tenant.tenant_id,
            location_id=location_id,
            timezone=settings.tenant.location_tz,
        )
        with SquareClient(settings.square) as client:
            result = run_backfill(
                client=client,
                store=store,
                tenant_id=settings.tenant.tenant_id,
                location_id=location_id,
                location_tz=settings.tenant.location_tz,
                start=start_dt,
                end=end_dt,
                page_limit=settings.square.page_limit,
                resume=not args.no_resume,
            )

    print(json.dumps(result.as_dict(), indent=2))
    if result.windows_failed:
        print(
            f"{result.windows_failed} window(s) failed — rerun to retry just those.",
            file=sys.stderr,
        )


def cmd_bucket(args: argparse.Namespace) -> None:
    settings = _settings()
    location_id = _location(settings)
    states = ("COMPLETED", "OPEN", "CANCELED") if args.include_canceled else ("COMPLETED", "OPEN")

    with open_store(settings.db_path, args.backend) as store:
        store.migrate()
        bounds = store.order_date_bounds(
            tenant_id=settings.tenant.tenant_id, location_id=location_id
        )
        if bounds is None:
            _fail("No rows in raw_orders. Run `kp seed` or `kp backfill` first.")

        first_day, last_day = bounds
        days = store.upsert_calendar_days(
            tenant_id=settings.tenant.tenant_id,
            location_id=location_id,
            rows=build_calendar(
                first_day,
                last_day,
                subdivision="UT",
                local_events=load_local_events(args.events_file),
            ),
        )
        print(f"Calendar: {days:,} days flagged")

        written = store.build_buckets(
            tenant_id=settings.tenant.tenant_id,
            location_id=location_id,
            include_states=states,
        )
    print(f"Wrote {written:,} buckets (states counted: {', '.join(states)})")


def cmd_items(args: argparse.Namespace) -> None:
    """Parse stored order payloads into raw_order_items. No Square calls."""
    settings = _settings()
    location_id = _location(settings)
    menu = load_menu(resolve_menu_path(args.menu_file))

    with open_store(settings.db_path, args.backend) as store:
        store.migrate()
        orders, written = reparse_items(
            store,
            tenant_id=settings.tenant.tenant_id,
            location_id=location_id,
            menu=menu,
        )
        if orders == 0:
            _fail("No stored order payloads. Run `kp seed` or `kp backfill` first.")
        menu_rows = store.rebuild_menu_items(
            tenant_id=settings.tenant.tenant_id, location_id=location_id
        )
    print(f"Parsed {orders:,} orders -> {written:,} item rows across {menu_rows} menu items")


def cmd_mix(args: argparse.Namespace) -> None:
    """Aggregate item mix and build the rush profile."""
    settings = _settings()
    location_id = _location(settings)
    states = ("COMPLETED", "OPEN", "CANCELED") if args.include_canceled else ("COMPLETED", "OPEN")

    with open_store(settings.db_path, args.backend) as store:
        store.migrate()
        if store.raw_order_item_count(
            tenant_id=settings.tenant.tenant_id, location_id=location_id
        ) == 0:
            _fail("No rows in raw_order_items. Run `kp items` first.")

        buckets = store.build_item_buckets(
            tenant_id=settings.tenant.tenant_id,
            location_id=location_id,
            include_states=states,
        )
        profile = store.build_item_mix(
            tenant_id=settings.tenant.tenant_id, location_id=location_id
        )
    print(f"item_buckets: {buckets:,} rows (sparse)")
    print(f"item_mix_profile: {profile:,} rows")


def cmd_rush(args: argparse.Namespace) -> None:
    """What comes out of the kitchen during a rush of this shape."""
    settings = _settings()
    location_id = _location(settings)

    with open_store(settings.db_path, args.backend) as store:
        store.migrate()
        rows = store.fetch_mix(
            tenant_id=settings.tenant.tenant_id,
            location_id=location_id,
            day_of_week=args.dow,
            daypart=args.daypart,
            volume_band=args.band,
            limit=args.top,
        )
        thresholds = [
            t for t in store.band_thresholds(
                tenant_id=settings.tenant.tenant_id, location_id=location_id
            )
            if t["day_of_week"] == args.dow and t["daypart"] == args.daypart
        ]

    if not rows:
        _fail(
            f"No mix profile for {DOW_NAMES[args.dow]} {args.daypart} / {args.band}. "
            "Run `kp mix`, or try a different daypart."
        )

    band_row = next((t for t in thresholds if t["volume_band"] == args.band), None)
    header = f"{DOW_NAMES[args.dow]} {args.daypart}, {args.band} volume"
    if band_row:
        header += (
            f"  ({band_row['min_orders']}-{band_row['max_orders']} orders "
            f"per 15 min, n={band_row['n_buckets']} buckets)"
        )
    print(f"\n{header}\n")
    print(f"  {'item':<20} {'cat':<8} {'share':>7} {'per order':>10} {'attach':>8}")
    print(f"  {'-' * 20} {'-' * 8} {'-' * 7} {'-' * 10} {'-' * 8}")
    for r in rows:
        print(
            f"  {(r['item_name'] or r['item_key'])[:20]:<20} {(r['category'] or '?')[:8]:<8} "
            f"{(r['share_of_quantity'] or 0):>6.1%} {(r['qty_per_order'] or 0):>10.2f} "
            f"{(r['attach_rate'] or 0):>7.1%}"
        )

    if args.orders:
        print(f"\n  Prep list for {args.orders} orders in this window:")
        for r in rows:
            units = (r["qty_per_order"] or 0) * args.orders
            if units >= 0.5:
                print(f"    {round(units):>4}  x  {r['item_name'] or r['item_key']}")
    print()


def cmd_doctor(args: argparse.Namespace) -> None:
    """What is configured, what is missing, and what to run next."""
    checks: list[tuple[bool, str]] = []
    try:
        settings = load_settings(require_square_token=False)
    except ConfigError as exc:
        print(f"  FAIL  config: {exc}")
        raise SystemExit(1) from exc

    checks.append((bool(settings.tenant.tenant_id), f"tenant_id = {settings.tenant.tenant_id}"))
    checks.append((
        bool(settings.tenant.location_id),
        f"location_id = {settings.tenant.location_id or '(unset — required)'}",
    ))
    checks.append((True, f"timezone = {settings.tenant.location_tz}"))
    checks.append((
        bool(settings.square.access_token),
        "SQUARE_ACCESS_TOKEN set" if settings.square.access_token
        else "SQUARE_ACCESS_TOKEN unset (fine for `kp seed`, required for `kp backfill`)",
    ))
    checks.append((True, f"square env = {settings.square.environment}"))
    checks.append((True, f"backends available = {', '.join(available_backends())}"))

    menu_path = resolve_menu_path(args.menu_file)
    menu = load_menu(menu_path)
    checks.append((
        bool(menu.items),
        f"menu = {menu_path} ({len(menu.items)} items)" if menu.items
        else f"menu missing at {menu_path} — item categories will all be 'other'",
    ))
    checks.append((
        menu_path.name != "menu.example.json",
        "menu is the real one" if menu_path.name != "menu.example.json"
        else "menu is the shipped EXAMPLE — copy data/menu.example.json to data/menu.json "
             "and put the real menu in it",
    ))
    events = load_local_events(DEFAULT_LOCAL_EVENTS)
    checks.append((
        bool(events),
        f"local events = {len(events)} dates" if events
        else f"no {DEFAULT_LOCAL_EVENTS} — USU game days etc. will not be flagged",
    ))

    print()
    for ok, message in checks:
        print(f"  {'ok  ' if ok else 'warn'}  {message}")

    try:
        with open_store(settings.db_path, args.backend) as store:
            store.migrate()
            if not settings.tenant.location_id:
                print(f"\n  db = {settings.db_path} (set KP_LOCATION_ID for row counts)\n")
                return
            s = store.summary(
                tenant_id=settings.tenant.tenant_id, location_id=settings.tenant.location_id
            )
    except Exception as exc:  # noqa: BLE001 - doctor must never crash
        print(f"\n  fail  database {settings.db_path}: {exc}\n")
        raise SystemExit(1) from exc

    print(f"\n  db = {settings.db_path}")
    stages = [
        ("raw_orders", s["orders_total"], "kp seed  /  kp backfill"),
        ("volume_buckets", s["buckets_total"], "kp bucket"),
        ("raw_order_items", s["item_rows"], "kp items"),
        ("item_mix_profile", s["mix_profile_rows"], "kp mix"),
    ]
    next_step = None
    for name, count, how in stages:
        print(f"  {'ok  ' if count else '--  '}  {name:<18} {count:>9,}")
        if not count and next_step is None:
            next_step = how
    print(f"\n  next: {next_step}\n" if next_step else "\n  all stages populated\n")


def cmd_pipeline(args: argparse.Namespace) -> None:
    """bucket -> items -> mix, in order."""
    for step in (cmd_bucket, cmd_items, cmd_mix):
        step(args)


def cmd_stats(args: argparse.Namespace) -> None:
    settings = _settings()
    location_id = _location(settings)

    with open_store(settings.db_path, args.backend) as store:
        store.migrate()
        s = store.summary(tenant_id=settings.tenant.tenant_id, location_id=location_id)

    if args.json:
        print(json.dumps(s, indent=2, default=str))
        return

    total_buckets = max(s["buckets_total"] or 0, 1)
    print(f"\nTenant / location : {settings.tenant.tenant_id} / {location_id}")
    print(f"raw_orders rows   : {s['orders_total']:,}")
    print(f"Date range (local): {s['first_order_local']}  ->  {s['last_order_local']}")
    print(f"Days with orders  : {s['distinct_days']:,}")
    print(f"Gross revenue     : ${(s['gross_revenue_cents'] or 0) / 100:,.2f}")
    print("\nOrders/day   min / mean / median / max")
    print(
        f"             {s['orders_per_day_min']} / {s['orders_per_day_mean']:.1f} / "
        f"{s['orders_per_day_median']:.1f} / {s['orders_per_day_max']}"
    )
    print(f"\nvolume_buckets rows: {s['buckets_total']:,}")
    print(f"Bucket range       : {s['bucket_first']}  ->  {s['bucket_last']}")
    print(
        f"Zero-order buckets : {s['buckets_zero']:,} "
        f"({(s['buckets_zero'] or 0) / total_buckets:.1%})"
    )
    print(f"Open-hours buckets : {s['buckets_open']:,}")
    print(f"Busiest bucket     : {s['busiest_bucket_orders']} orders in 15 min")
    print("\nItem level")
    print(f"  raw_order_items  : {s['item_rows']:,}")
    print(f"  menu_items       : {s['menu_items']:,}")
    print(f"  item_buckets     : {s['item_bucket_rows']:,} (sparse)")
    print(f"  item_mix_profile : {s['mix_profile_rows']:,}")
    print(f"\nBy channel : {s['by_channel']}")
    print(f"By state   : {s['by_state']}\n")


# --- entry point ----------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kp", description="KitchenPilot Phase 1: Square ingestion + time bucketing."
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument(
        "--backend",
        choices=["duckdb", "sqlite"],
        default=None,
        help=f"Storage backend. Default: inferred from KP_DB_PATH. Available: "
             f"{', '.join(available_backends())}",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Create schema and register the location.")
    p_init.add_argument("--display-name", default="Cooks Underground")
    p_init.add_argument("--subdivision", default="UT", help="State code for the holiday calendar.")
    p_init.set_defaults(func=cmd_init)

    p_seed = sub.add_parser("seed", help="Load synthetic history (no Square credentials).")
    p_seed.add_argument("--years", type=float, default=2.0)
    p_seed.add_argument("--seed", type=int, default=20260911, help="Same seed = same data.")
    p_seed.set_defaults(func=cmd_seed)

    p_back = sub.add_parser("backfill", help="Pull real history from the Square Orders API.")
    p_back.add_argument("--start", help="ISO date, e.g. 2024-09-01. Default: 2 years ago.")
    p_back.add_argument("--end", help="ISO date, exclusive. Default: now.")
    p_back.add_argument("--no-resume", action="store_true", help="Redo completed windows.")
    p_back.set_defaults(func=cmd_backfill)

    p_bucket = sub.add_parser("bucket", help="Rebuild volume_buckets from raw_orders.")
    p_bucket.add_argument(
        "--include-canceled",
        action="store_true",
        help="Count CANCELED orders as volume. Off by default — they never hit the line.",
    )
    p_bucket.add_argument("--events-file", type=Path, default=DEFAULT_LOCAL_EVENTS)
    p_bucket.set_defaults(func=cmd_bucket)

    p_items = sub.add_parser(
        "items",
        help="Parse stored order payloads into raw_order_items. Makes no Square calls.",
    )
    p_items.add_argument("--menu-file", type=Path, default=None)
    p_items.set_defaults(func=cmd_items)

    p_mix = sub.add_parser("mix", help="Aggregate item mix and build the rush profile.")
    p_mix.add_argument("--include-canceled", action="store_true")
    p_mix.set_defaults(func=cmd_mix)

    p_rush = sub.add_parser("rush", help="What gets ordered during a rush of this shape.")
    p_rush.add_argument("--dow", type=int, default=4, choices=range(7),
                        help="0=Mon .. 6=Sun. Default 4 (Friday).")
    p_rush.add_argument("--daypart", default="dinner", choices=DAYPARTS)
    p_rush.add_argument("--band", default="high", choices=BANDS)
    p_rush.add_argument("--top", type=int, default=15)
    p_rush.add_argument("--orders", type=int, default=None,
                        help="Turn shares into a prep list for this many orders.")
    p_rush.set_defaults(func=cmd_rush)

    p_doctor = sub.add_parser("doctor", help="What is configured, missing, and what to run next.")
    p_doctor.add_argument("--menu-file", type=Path, default=None)
    p_doctor.set_defaults(func=cmd_doctor)

    p_pipe = sub.add_parser("pipeline", help="Run bucket -> items -> mix in order.")
    p_pipe.add_argument("--include-canceled", action="store_true")
    p_pipe.add_argument("--events-file", type=Path, default=DEFAULT_LOCAL_EVENTS)
    p_pipe.add_argument("--menu-file", type=Path, default=None)
    p_pipe.set_defaults(func=cmd_pipeline)

    p_stats = sub.add_parser("stats", help="Row counts, date range, orders/day min/max/mean.")
    p_stats.add_argument("--json", action="store_true")
    p_stats.set_defaults(func=cmd_stats)

    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    _configure_logging(args.verbose)
    args.func(args)


if __name__ == "__main__":
    main()
