"""Synthetic Square-shaped order history.

Purpose: make the whole pipeline testable and the accuracy report real *before*
anyone has Square credentials. It emits rows in the same normalized shape the
Square adapter produces, with structure a real Logan restaurant would have --
lunch and dinner peaks, a weekend lift, a USU-semester effect, a summer slump,
holiday spikes and closures, plus overdispersed noise so the model cannot
cheat.

This is a test fixture. It is not a simulator and no conclusion about the real
restaurant should ever be drawn from it -- it only proves the plumbing and the
scoring are correct.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from .calendar_usu import holiday_name, usu_phase

# Relative intensity by half-hour slot, 10:30 -> 21:00.
_SHAPE = {
    630: 0.20, 660: 0.55, 690: 1.00, 720: 1.15, 750: 0.85, 780: 0.45,
    810: 0.25, 840: 0.20, 870: 0.22, 900: 0.30, 930: 0.45, 960: 0.70,
    990: 1.10, 1020: 1.35, 1050: 1.25, 1080: 0.95, 1110: 0.70, 1140: 0.50,
    1170: 0.35, 1200: 0.22, 1230: 0.12,
}
_DOW_LIFT = {0: 0.72, 1: 0.80, 2: 0.88, 3: 1.00, 4: 1.38, 5: 1.45, 6: 0.55}
_PHASE_LIFT = {
    "in_session": 1.15, "finals": 0.92, "break": 0.70,
    "summer": 0.62, "closed_term": 0.72,
}
_HOLIDAY_LIFT = {
    "valentines": 1.6, "new_years_eve": 1.35, "pioneer_day": 1.2,
    "independence_day": 0.7, "christmas_eve": 0.4, "christmas": 0.0,
    "new_years_day": 0.0, "thanksgiving": 0.0,
}


def generate_orders(
    start: str = "2025-06-01",
    end: str = "2026-08-25",
    location_id: str = "SANDBOX_LOC_1",
    tz: str = "America/Denver",
    base_rate: float = 6.5,
    growth_per_year: float = 0.10,
    seed: int = 7,
) -> pd.DataFrame:
    """Return a normalized-order DataFrame ready for ``core.buckets.to_buckets``."""
    rng = np.random.default_rng(seed)
    days = pd.date_range(start, end, freq="D")
    t0 = days[0]

    records = []
    oid = 0
    for day in days:
        d = day.date()
        if d.weekday() == 6 and rng.random() < 0.15:
            continue  # occasional Sunday closure
        phase = usu_phase(d)
        hol = holiday_name(d)
        lift = (
            _DOW_LIFT[d.weekday()]
            * _PHASE_LIFT.get(phase, 1.0)
            * _HOLIDAY_LIFT.get(hol, 1.0)
        )
        lift *= 1.0 + growth_per_year * ((day - t0).days / 365.25)
        # Week-to-week drift: real demand is autocorrelated, not iid.
        lift *= float(np.exp(rng.normal(0, 0.10)))

        for tod, shape in _SHAPE.items():
            lam = base_rate * shape * lift
            if lam <= 0:
                continue
            # Gamma-Poisson (negative binomial) -> realistic overdispersion.
            lam_eff = rng.gamma(shape=8.0, scale=lam / 8.0)
            n = int(rng.poisson(lam_eff))
            for _ in range(n):
                offset = int(rng.integers(0, 30))
                ts = pd.Timestamp(d).tz_localize(tz) + pd.Timedelta(
                    minutes=int(tod) + offset
                )
                qty = int(rng.integers(1, 5))
                oid += 1
                records.append(
                    {
                        "order_id": f"SYN{oid:08d}",
                        "location_id": location_id,
                        "source_name": "Square Kiosk" if rng.random() < 0.7 else "Square POS",
                        "state": "COMPLETED",
                        "version": 1,
                        "created_at": ts.tz_convert("UTC"),
                        "closed_at": (ts + pd.Timedelta(minutes=int(rng.integers(8, 45)))).tz_convert("UTC"),
                        "item_qty": float(qty),
                        "line_item_count": qty,
                        "net_amount_cents": int(qty * rng.integers(1100, 1900)),
                    }
                )

    return pd.DataFrame.from_records(records)
