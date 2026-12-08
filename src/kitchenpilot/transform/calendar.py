"""Per-day calendar flags: public holidays, restaurant observances, local events.

Three sources, merged:

1. Public holidays — from the `holidays` package when installed (US + state
   subdivision, so Utah's Pioneer Day appears alongside the federal set). When
   it is absent, a built-in calculator covers the US federal set plus Pioneer
   Day, so `is_holiday` is never silently all-false.

2. Restaurant observances — Valentine's Day, Mother's Day, Father's Day,
   Halloween, Christmas Eve, New Year's Eve. These are not public holidays and
   no holiday package flags them, but for a restaurant Mother's Day outranks
   most federal holidays on volume. Always computed.

3. Local events — NOT hardcoded. For a downtown Logan restaurant a USU home
   game or move-in weekend moves volume more than most holidays, but those
   dates are schedule-specific, so they load from a JSON file the operator
   maintains. See data/local_events.example.json.

On top of those, every day carries its USU academic phase (see usu_calendar),
which is the strongest exogenous regressor available for this location.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from kitchenpilot.transform.usu_calendar import annotate as usu_annotate

log = logging.getLogger(__name__)

CalendarRow = dict[str, Any]

MONDAY, THURSDAY, SUNDAY = 0, 3, 6


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """nth (1-based) `weekday` of the month."""
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    """Last `weekday` of the month."""
    next_month = date(year + (month == 12), (month % 12) + 1, 1)
    last = next_month - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def _builtin_public_holidays(years: list[int], subdivision: str | None) -> dict[date, str]:
    """US federal holidays, plus Utah's Pioneer Day when subdivision is UT."""
    out: dict[date, str] = {}
    for year in years:
        out[date(year, 1, 1)] = "New Year's Day"
        out[_nth_weekday(year, 1, MONDAY, 3)] = "Martin Luther King Jr. Day"
        out[_nth_weekday(year, 2, MONDAY, 3)] = "Washington's Birthday"
        out[_last_weekday(year, 5, MONDAY)] = "Memorial Day"
        out[date(year, 6, 19)] = "Juneteenth National Independence Day"
        out[date(year, 7, 4)] = "Independence Day"
        out[_nth_weekday(year, 9, MONDAY, 1)] = "Labor Day"
        out[_nth_weekday(year, 10, MONDAY, 2)] = "Columbus Day"
        out[date(year, 11, 11)] = "Veterans Day"
        out[_nth_weekday(year, 11, THURSDAY, 4)] = "Thanksgiving"
        out[date(year, 12, 25)] = "Christmas Day"
        if (subdivision or "").upper() == "UT":
            out[date(year, 7, 24)] = "Pioneer Day"
    return out


def _public_holidays(
    years: list[int], country: str, subdivision: str | None
) -> dict[date, str]:
    try:
        import holidays as holidays_pkg
    except ImportError:
        log.info("`holidays` not installed; using built-in US federal calendar")
        return _builtin_public_holidays(years, subdivision)

    try:
        table = holidays_pkg.country_holidays(country, subdiv=subdivision, years=years)
    except (KeyError, NotImplementedError):
        log.warning("no holiday data for %s/%s; falling back to %s", country, subdivision, country)
        table = holidays_pkg.country_holidays(country, years=years)
    return {day: name for day, name in table.items()}


def _restaurant_observances(years: list[int]) -> dict[date, str]:
    """Non-holiday days that reliably move restaurant covers."""
    out: dict[date, str] = {}
    for year in years:
        out[date(year, 2, 14)] = "Valentine's Day"
        out[_nth_weekday(year, 5, SUNDAY, 2)] = "Mother's Day"
        out[_nth_weekday(year, 6, SUNDAY, 3)] = "Father's Day"
        out[date(year, 10, 31)] = "Halloween"
        out[date(year, 12, 24)] = "Christmas Eve"
        out[date(year, 12, 31)] = "New Year's Eve"
    return out


def load_local_events(path: str | Path | None) -> dict[date, str]:
    """Load {date: event_name} from JSON: {"2025-09-06": "USU home game"}."""
    if not path:
        return {}
    file = Path(path)
    if not file.exists():
        log.info("no local events file at %s; continuing without local events", file)
        return {}

    raw = json.loads(file.read_text())
    events: dict[date, str] = {}
    for key, name in raw.items():
        if key.startswith("_"):  # comment keys
            continue
        try:
            events[date.fromisoformat(key)] = str(name)
        except ValueError:
            log.warning("skipping unparseable local event date %r", key)
    log.info("loaded %d local events from %s", len(events), file)
    return events


def build_calendar(
    start: date,
    end: date,
    *,
    country: str = "US",
    subdivision: str | None = "UT",
    local_events: dict[date, str] | None = None,
) -> Iterator[CalendarRow]:
    """Yield one row per day in [start, end] inclusive."""
    years = list(range(start.year, end.year + 1))
    # Public holidays win name collisions with observances.
    holiday_map = _restaurant_observances(years) | _public_holidays(years, country, subdivision)
    events = local_events or {}

    current = start
    while current <= end:
        holiday_name = holiday_map.get(current)
        event_name = events.get(current)
        yield {
            "cal_date": current,
            "is_holiday": holiday_name is not None,
            "holiday_name": holiday_name,
            "is_local_event": event_name is not None,
            "local_event_name": event_name,
            **usu_annotate(current),
        }
        current += timedelta(days=1)
