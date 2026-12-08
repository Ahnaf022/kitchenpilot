"""Synthetic Square order generator, with line items.

Why this exists: a Square *sandbox* account starts empty. There is no two years
of history in it, so the pipeline cannot be validated end to end against sandbox
alone. This emits Square-shaped Order objects — line items included — that flow
through the exact same normalize → upsert path a real backfill uses, so swapping
in a production token later changes nothing downstream.

The demand model is opinionated toward a downtown Logan burger restaurant:

  * closed Sundays (common for Utah restaurants)
  * bimodal lunch/dinner arrivals, dinner heavier
  * Friday and Saturday well above midweek
  * USU academic phase drives the season, not month-of-year — this is a college
    town and the summer trough is students leaving, not weather
  * gamma-Poisson (negative binomial) arrivals, so bucket counts are properly
    overdispersed and a model cannot cheat on unrealistically tidy variance
  * modest year-over-year growth; online ordering takes share from POS
  * ~1.8% CANCELED orders, so state filtering gets exercised
  * **mix shifts with rush intensity** — when a bucket runs hot, share moves to
    the fast items (Classic Smash, plain Fries) and away from the fussy ones
    (Truffle Burger, shakes). Without this the item-mix profile would have
    nothing to find and the feature could not be validated.

Tax is deliberately not modeled: order total_money equals the sum of its line
items, so every reconciliation is exact. Real Square data will carry tax.

This is a test fixture. No conclusion about the real restaurant should be drawn
from it — it proves the plumbing and the aggregation are correct.
"""

from __future__ import annotations

import math
import random
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from kitchenpilot.transform.menu import Menu, load_menu, normalized_shares
from kitchenpilot.transform.usu_calendar import usu_phase

# dow (0=Mon) -> (open hour, close hour) local; None = closed
SERVICE_HOURS: dict[int, tuple[float, float] | None] = {
    0: (11.0, 21.0), 1: (11.0, 21.0), 2: (11.0, 21.0), 3: (11.0, 21.0),
    4: (11.0, 22.0), 5: (11.0, 22.0), 6: None,
}

BUSINESS_HOURS_ROWS: list[tuple[int, str | None, str | None]] = [
    (0, "11:00", "21:00"), (1, "11:00", "21:00"), (2, "11:00", "21:00"),
    (3, "11:00", "21:00"), (4, "11:00", "22:00"), (5, "11:00", "22:00"),
    (6, None, None),
]

DOW_MULTIPLIER = {0: 0.80, 1: 0.84, 2: 0.90, 3: 1.00, 4: 1.38, 5: 1.42, 6: 0.0}

# USU phase lift — the real seasonality here. Ported from KitchenPilot v1.
PHASE_MULTIPLIER = {
    "in_session": 1.15,
    "finals": 0.92,
    "break": 0.70,
    "summer": 0.62,
    "closed_term": 0.72,
}

TARGET_DAILY_ORDERS = 128.0
ANNUAL_GROWTH = 0.10
CANCEL_RATE = 0.018
GAMMA_SHAPE = 8.0          # lower = more overdispersed bucket counts

# Rush intensity -> band_strength for the mix tilt. A bucket at REF orders is
# "normal" (0.0); SPAN above it is fully slammed (+1.0).
RUSH_REFERENCE = 5.0
RUSH_SPAN = 6.0

CHANNEL_DRIFT = [("pos", 0.74, 0.66), ("kiosk", 0.12, 0.13), ("online", 0.14, 0.21)]
CHANNEL_SOURCE_NAME = {
    "pos": "Square Point of Sale",
    "kiosk": "Square Kiosk",
    "online": "Square Online",
}

BURGERS_PER_ORDER = {1: 0.72, 2: 0.22, 3: 0.06}

_CLOSED_MONTH_DAY = {(12, 25), (1, 1)}
_REDUCED_MONTH_DAY = {(12, 24): 0.55, (7, 4): 0.60, (7, 24): 0.70, (12, 31): 1.30,
                      (2, 14): 1.55}

DEFAULT_MENU_PATH = Path("data/menu.json")
FALLBACK_MENU_PATH = Path("data/menu.example.json")


# --- demand shape ---------------------------------------------------------

def _gauss_pdf(x: float, mu: float, sigma: float) -> float:
    return math.exp(-0.5 * ((x - mu) / sigma) ** 2) / (sigma * math.sqrt(2 * math.pi))


def _intensity(hour: float) -> float:
    """Relative arrival intensity at a given local hour. Bimodal, dinner-heavy."""
    lunch = 0.36 * _gauss_pdf(hour, 12.4, 0.62)
    afternoon = 0.10 * (1.0 / 3.0 if 14.0 <= hour < 17.0 else 0.0)
    dinner = 0.54 * _gauss_pdf(hour, 18.5, 0.95)
    return lunch + afternoon + dinner


def _slot_hours(open_h: float, close_h: float) -> list[float]:
    slots = []
    t = open_h
    while t < close_h:
        slots.append(t)
        t += 0.25
    return slots


def _fourth_thursday_november(year: int) -> date:
    first = date(year, 11, 1)
    offset = (3 - first.weekday()) % 7
    return first + timedelta(days=offset + 21)


def _day_multiplier(day: date) -> float:
    if (day.month, day.day) in _CLOSED_MONTH_DAY:
        return 0.0
    if day == _fourth_thursday_november(day.year):
        return 0.0
    return _REDUCED_MONTH_DAY.get((day.month, day.day), 1.0)


def _channel_shares(progress: float) -> tuple[list[str], list[float]]:
    shares = [(n, lo + (hi - lo) * progress) for n, lo, hi in CHANNEL_DRIFT]
    total = sum(s for _, s in shares)
    return [n for n, _ in shares], [s / total for _, s in shares]


def _band_strength(order_count: int) -> float:
    """Map realized bucket busyness onto the mix tilt, clamped to [-1, 1]."""
    raw = (order_count - RUSH_REFERENCE) / RUSH_SPAN
    return max(-1.0, min(1.0, raw))


def resolve_menu_path(path: str | Path | None = None) -> Path:
    """data/menu.json if present, else the shipped example."""
    if path:
        return Path(path)
    return DEFAULT_MENU_PATH if DEFAULT_MENU_PATH.exists() else FALLBACK_MENU_PATH


# --- line item assembly ---------------------------------------------------

def _build_line_items(
    rng: random.Random, menu: Menu, band_strength: float, order_id: str
) -> list[dict[str, Any]]:
    lines: list[dict[str, Any]] = []

    def add(category: str, units: int) -> None:
        pool = menu.by_category(category)
        if not pool or units <= 0:
            return
        shares = normalized_shares(pool, band_strength=band_strength)
        for _ in range(units):
            item = rng.choices(pool, weights=shares)[0]
            uid = f"{order_id}-{len(lines):02d}"
            lines.append(
                {
                    "uid": uid,
                    "catalog_object_id": f"CAT-{item.name.upper().replace(' ', '-')}",
                    "name": item.name,
                    "variation_name": "Regular",
                    "quantity": "1",
                    "item_type": "ITEM",
                    "base_price_money": {"amount": item.price_cents, "currency": "USD"},
                    "gross_sales_money": {"amount": item.price_cents, "currency": "USD"},
                    "total_money": {"amount": item.price_cents, "currency": "USD"},
                }
            )

    counts = list(BURGERS_PER_ORDER)
    weights = [BURGERS_PER_ORDER[c] for c in counts]
    n_burgers = rng.choices(counts, weights=weights)[0]
    add("burger", n_burgers)

    for category in ("side", "drink", "shake"):
        spec = menu.category_spec(category)
        if spec is None:
            continue
        if rng.random() < spec.attach_rate:
            units = 1
            # Larger parties order more of the cheap attachments.
            if n_burgers > 1 and rng.random() < 0.45:
                units = min(n_burgers, 3)
            add(category, units)

    if not lines:  # menu file missing entirely
        lines.append(
            {
                "uid": f"{order_id}-00",
                "name": "Unnamed item",
                "quantity": "1",
                "item_type": "ITEM",
                "base_price_money": {"amount": 1200, "currency": "USD"},
                "gross_sales_money": {"amount": 1200, "currency": "USD"},
                "total_money": {"amount": 1200, "currency": "USD"},
            }
        )
    return lines


# --- generator ------------------------------------------------------------

def generate_orders(
    *,
    start: date,
    end: date,
    location_id: str,
    timezone: str = "America/Denver",
    seed: int = 20260911,
    menu: Menu | None = None,
    menu_path: str | Path | None = None,
) -> Iterator[dict[str, Any]]:
    """Yield Square-shaped Order dicts for every open day in [start, end]."""
    rng = random.Random(seed)
    tz = ZoneInfo(timezone)
    active_menu = menu if menu is not None else load_menu(resolve_menu_path(menu_path))

    total_days = max((end - start).days, 1)
    counter = 0
    current = start

    while current <= end:
        dow = current.weekday()
        hours = SERVICE_HOURS[dow]
        holiday_mult = _day_multiplier(current)

        if hours is None or holiday_mult == 0.0:
            current += timedelta(days=1)
            continue

        open_h, close_h = hours
        slots = _slot_hours(open_h, close_h)
        shape_total = sum(_intensity(h) for h in slots) or 1.0
        progress = (current - start).days / total_days

        day_lift = (
            DOW_MULTIPLIER[dow]
            * PHASE_MULTIPLIER.get(usu_phase(current), 1.0)
            * holiday_mult
            * (1.0 + ANNUAL_GROWTH * progress * (total_days / 365.0))
            * math.exp(rng.gauss(0.0, 0.10))   # week-to-week drift
        )
        base_slot_rate = TARGET_DAILY_ORDERS * day_lift / shape_total
        channels, channel_weights = _channel_shares(progress)

        for slot_hour in slots:
            lam = base_slot_rate * _intensity(slot_hour)
            if lam <= 0:
                continue
            # Gamma-Poisson mixture -> negative binomial counts, i.e. realistic
            # overdispersion rather than tidy Poisson variance.
            lam_effective = rng.gammavariate(GAMMA_SHAPE, lam / GAMMA_SHAPE)
            n_orders = _poisson(rng, lam_effective)
            if n_orders <= 0:
                continue

            band_strength = _band_strength(n_orders)

            for _ in range(n_orders):
                minute_offset = rng.randrange(15)
                second = rng.randrange(60)
                hour = int(slot_hour)
                minute = int(round((slot_hour - hour) * 60)) + minute_offset

                local_dt = datetime(
                    current.year, current.month, current.day, hour, minute, second, tzinfo=tz
                )
                created_utc = local_dt.astimezone(UTC)

                counter += 1
                order_id = f"SIM{counter:08d}"
                channel = rng.choices(channels, weights=channel_weights)[0]
                canceled = rng.random() < CANCEL_RATE
                prep_minutes = rng.randint(7, 26)

                line_items = _build_line_items(rng, active_menu, band_strength, order_id)
                total_cents = sum(li["total_money"]["amount"] for li in line_items)

                yield {
                    "id": order_id,
                    "location_id": location_id,
                    "created_at": created_utc.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                    "updated_at": (
                        created_utc + timedelta(minutes=prep_minutes)
                    ).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                    "closed_at": None if canceled else (
                        created_utc + timedelta(minutes=prep_minutes)
                    ).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                    "state": "CANCELED" if canceled else "COMPLETED",
                    "version": 1,
                    "source": {"name": CHANNEL_SOURCE_NAME[channel]},
                    "total_money": {"amount": total_cents, "currency": "USD"},
                    "net_amounts": {"total_money": {"amount": total_cents, "currency": "USD"}},
                    "line_items": line_items,
                }

        current += timedelta(days=1)


def _poisson(rng: random.Random, lam: float) -> int:
    """Knuth's algorithm for small lambda; normal approximation above 30."""
    if lam <= 0:
        return 0
    if lam > 30:
        value = rng.gauss(lam, math.sqrt(lam))
        return max(0, int(round(value)))
    target = math.exp(-lam)
    k = 0
    product = rng.random()
    while product > target:
        k += 1
        product *= rng.random()
        if k > 1000:
            break
    return k
