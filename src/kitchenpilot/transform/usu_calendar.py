"""USU academic calendar — the dominant exogenous demand driver in Logan.

Ported from KitchenPilot v1, rewritten stdlib-only (no pandas).

Why this beats month-of-year seasonality
----------------------------------------
The largest swing in downtown Logan foot traffic is not "which month is it" —
it is whether Utah State (~28k students) is in session. Month-of-year makes a
model learn "January is slow" when the real fact is "the dorms are empty until
the 5th." Encoding the term calendar gives a clean, near-causal regressor
instead of forcing the model to infer a step function out of two noisy years.

Dates are a plain data table, not scraped, so a wrong date is a one-line fix
rather than a debugging session. Update `USU_TERMS` each year.

Verified against the USU catalog on 2026-09-11:
  * fall2025 / spring2026 / summer2026 — confirmed exact
  * fall2026 / spring2027 — confirmed exact
  * spring2025 — confirmed exact
  * fall2024 — UNVERIFIED. The 2024-25 catalog page is no longer public.
    Re-check it if a backfill reaches that far and the term boundary matters.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

PHASES = ("in_session", "finals", "break", "summer", "closed_term")


@dataclass(frozen=True, slots=True)
class Term:
    name: str
    classes_start: date
    classes_end: date
    finals_start: date
    finals_end: date
    breaks: tuple[tuple[date, date], ...] = ()


def _d(value: str) -> date:
    return date.fromisoformat(value)


USU_TERMS: tuple[Term, ...] = (
    Term(  # UNVERIFIED — 2024-25 catalog no longer public.
        name="fall2024",
        classes_start=_d("2024-08-26"),
        classes_end=_d("2024-12-06"),
        finals_start=_d("2024-12-09"),
        finals_end=_d("2024-12-13"),
        breaks=((_d("2024-10-11"), _d("2024-10-11")), (_d("2024-11-27"), _d("2024-11-29"))),
    ),
    Term(
        name="spring2025",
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

# Summer general sessions — far lower campus population than fall/spring.
USU_SUMMER: tuple[tuple[date, date], ...] = (
    (_d("2025-05-05"), _d("2025-08-08")),
    (_d("2026-05-04"), _d("2026-08-07")),
    (_d("2027-05-10"), _d("2027-08-13")),
)


def usu_phase(day: date) -> str:
    """The USU calendar phase for a date: one of PHASES."""
    for term in USU_TERMS:
        if term.finals_start <= day <= term.finals_end:
            return "finals"
        if term.classes_start <= day <= term.classes_end:
            for break_start, break_end in term.breaks:
                if break_start <= day <= break_end:
                    return "break"
            return "in_session"
    for summer_start, summer_end in USU_SUMMER:
        if summer_start <= day <= summer_end:
            return "summer"
    return "closed_term"


def days_since_term_start(day: date) -> int:
    """Days to the nearest term start. Captures the welcome-week surge that a
    flat in_session flag misses entirely. Capped at 999 when no term is known."""
    distances = [abs((day - term.classes_start).days) for term in USU_TERMS]
    return min(distances) if distances else 999


def is_term_first_week(day: date) -> bool:
    return any(0 <= (day - term.classes_start).days <= 6 for term in USU_TERMS)


def annotate(day: date) -> dict[str, object]:
    """All USU-derived features for one date."""
    return {
        "usu_phase": usu_phase(day),
        "days_since_term_start": days_since_term_start(day),
        "is_term_first_week": is_term_first_week(day),
    }
