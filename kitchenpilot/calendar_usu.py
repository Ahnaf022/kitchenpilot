"""Local demand calendar for a downtown Logan, UT restaurant.

Why this exists
---------------
The single largest exogenous driver of foot traffic in downtown Logan is not
"month of year" -- it is whether Utah State University (~28k students) is in
session. Generic month-of-year seasonality will try to learn "January is slow"
when the real fact is "the dorms are empty until the 5th". Encoding the USU
calendar directly gives the model a clean, causal-ish regressor instead of
making it infer a step function from two noisy years.

Dates below are transcribed from the USU catalog academic calendars. Update
`USU_TERMS` each year -- it is deliberately a plain data table, not scraped,
so a wrong date is a one-line fix rather than a debugging session.

Sources:
  2025-2026: https://catalog.usu.edu/pages/Kd7pupqwliIF8RdAbYhx
  2026-2027: https://catalog.usu.edu/pages/BE3eydcZFJn50bDP0zEQ
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

import pandas as pd

# Phases, ordered roughly by expected demand impact.
PHASES = ["in_session", "finals", "break", "summer", "closed_term"]


@dataclass(frozen=True)
class Term:
    name: str
    classes_start: dt.date
    classes_end: dt.date
    finals_start: dt.date
    finals_end: dt.date
    breaks: tuple[tuple[dt.date, dt.date], ...] = ()


def _d(s: str) -> dt.date:
    return dt.date.fromisoformat(s)


USU_TERMS: tuple[Term, ...] = (
    Term(
        name="fall2024",  # APPROXIMATE - verify against the 2024-25 catalog if
        classes_start=_d("2024-08-26"),  # backfill actually reaches this far.
        classes_end=_d("2024-12-06"),
        finals_start=_d("2024-12-09"),
        finals_end=_d("2024-12-13"),
        breaks=((_d("2024-10-11"), _d("2024-10-11")), (_d("2024-11-27"), _d("2024-11-29"))),
    ),
    Term(
        name="spring2025",  # APPROXIMATE - see note above.
        classes_start=_d("2025-01-06"),
        classes_end=_d("2025-04-22"),
        finals_start=_d("2025-04-23"),
        finals_end=_d("2025-04-29"),
        breaks=((_d("2025-03-10"), _d("2025-03-14")),),
    ),
    Term(
        name="fall2025",
        classes_start=_d("2025-08-25"),
        classes_end=_d("2025-12-05"),
        finals_start=_d("2025-12-08"),
        finals_end=_d("2025-12-12"),
        breaks=((_d("2025-10-10"), _d("2025-10-10")), (_d("2025-11-26"), _d("2025-11-28"))),
    ),
    Term(
        name="spring2026",
        classes_start=_d("2026-01-05"),
        classes_end=_d("2026-04-21"),
        finals_start=_d("2026-04-22"),
        finals_end=_d("2026-04-28"),
        breaks=((_d("2026-03-09"), _d("2026-03-13")),),
    ),
    Term(
        name="fall2026",
        classes_start=_d("2026-08-31"),
        classes_end=_d("2026-12-11"),
        finals_start=_d("2026-12-14"),
        finals_end=_d("2026-12-18"),
        breaks=((_d("2026-10-09"), _d("2026-10-09")), (_d("2026-11-25"), _d("2026-11-27"))),
    ),
    Term(
        name="spring2027",
        classes_start=_d("2027-01-11"),
        classes_end=_d("2027-04-27"),
        finals_start=_d("2027-04-28"),
        finals_end=_d("2027-05-04"),
        breaks=((_d("2027-03-08"), _d("2027-03-12")),),
    ),
)

# Summer general sessions (much lower campus population than fall/spring).
USU_SUMMER: tuple[tuple[dt.date, dt.date], ...] = (
    (_d("2025-05-05"), _d("2025-08-08")),
    (_d("2026-05-04"), _d("2026-08-07")),
    (_d("2027-05-10"), _d("2027-08-13")),
)

# Holidays that visibly move a downtown restaurant either direction.
# Closed-ish / dead: Thanksgiving Day, Christmas. Busy: Valentine's, Mother's Day.
FIXED_HOLIDAYS = {
    (1, 1): "new_years_day",
    (2, 14): "valentines",
    (7, 4): "independence_day",
    (7, 24): "pioneer_day",  # Utah state holiday - genuinely large here.
    (12, 24): "christmas_eve",
    (12, 25): "christmas",
    (12, 31): "new_years_eve",
}


def usu_phase(day: dt.date) -> str:
    """Return the USU calendar phase for a given date."""
    for t in USU_TERMS:
        if t.finals_start <= day <= t.finals_end:
            return "finals"
        if t.classes_start <= day <= t.classes_end:
            for b0, b1 in t.breaks:
                if b0 <= day <= b1:
                    return "break"
            return "in_session"
    for s0, s1 in USU_SUMMER:
        if s0 <= day <= s1:
            return "summer"
    return "closed_term"


def holiday_name(day: dt.date) -> str | None:
    return FIXED_HOLIDAYS.get((day.month, day.day))


def annotate(dates: pd.Series) -> pd.DataFrame:
    """Vectorized-ish annotation of a Series of dates -> calendar feature frame."""
    d = pd.to_datetime(pd.Series(dates)).dt.date
    out = pd.DataFrame(index=pd.Index(range(len(d))))
    out["usu_phase"] = [usu_phase(x) for x in d]
    out["holiday"] = [holiday_name(x) for x in d]
    out["is_holiday"] = out["holiday"].notna()
    # Distance to term start captures the "welcome week is insane" effect that a
    # flat in_session flag misses entirely.
    starts = sorted(t.classes_start for t in USU_TERMS)
    out["days_since_term_start"] = [
        min((abs((x - s).days) for s in starts), default=999) for x in d
    ]
    out["is_term_first_week"] = [
        any(0 <= (x - t.classes_start).days <= 6 for t in USU_TERMS) for x in d
    ]
    return out
