"""Forecast error metrics, chosen for count data that is often near zero.

Ported from KitchenPilot v1 and rewritten stdlib-only. Nothing in Phase 1 uses
these — they live here so Phase 2 starts with the right metrics instead of
reaching for MAPE by reflex.

On MAPE
-------
MAE is the headline. MAPE is computed but deliberately *guarded*, because it is
close to useless on this dataset and using it unguarded produces a number that
looks catastrophic while the forecast is fine:

  * It divides by the actual. A 2:30pm Tuesday bucket with 1 real ticket and a
    forecast of 2 scores 100% error. Twenty such buckets drown out a perfectly
    forecast dinner rush.
  * It is asymmetric: under-forecasting caps at 100%, over-forecasting does not.
    A model can lower its MAPE just by predicting low — exactly the wrong bias
    for staffing.
  * It is undefined at actual = 0, and this series is full of zeros by design.

WAPE (sum|error| / sum|actual|) is the percentage metric that works here: it
aggregates before dividing, so the dinner rush dominates the number the way it
dominates the kitchen. It is the one to quote to a GM.

BIAS is tracked separately and matters as much as magnitude. Being off by 3
tickets in both directions is noise; being under by 3 every single Friday is a
staffing failure with a systematic cause.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

MAPE_MIN_ACTUAL = 5.0  # below this, MAPE is noise; excluded and reported as such


def _pairs(actual: Sequence[float], pred: Sequence[float]) -> list[tuple[float, float]]:
    if len(actual) != len(pred):
        raise ValueError(f"length mismatch: {len(actual)} actual vs {len(pred)} predicted")
    return [(float(a), float(p)) for a, p in zip(actual, pred, strict=True)]


def mae(actual: Sequence[float], pred: Sequence[float]) -> float:
    rows = _pairs(actual, pred)
    if not rows:
        return math.nan
    return sum(abs(a - p) for a, p in rows) / len(rows)


def rmse(actual: Sequence[float], pred: Sequence[float]) -> float:
    rows = _pairs(actual, pred)
    if not rows:
        return math.nan
    return math.sqrt(sum((a - p) ** 2 for a, p in rows) / len(rows))


def wape(actual: Sequence[float], pred: Sequence[float]) -> float:
    """Weighted absolute percentage error. Stable when actuals hit zero."""
    rows = _pairs(actual, pred)
    denominator = sum(abs(a) for a, _ in rows)
    if denominator == 0:
        return math.nan
    return sum(abs(a - p) for a, p in rows) / denominator


def smape(actual: Sequence[float], pred: Sequence[float]) -> float:
    rows = _pairs(actual, pred)
    usable = [(a, p) for a, p in rows if (abs(a) + abs(p)) > 0]
    if not usable:
        return math.nan
    return sum(abs(a - p) / ((abs(a) + abs(p)) / 2.0) for a, p in usable) / len(usable)


def mape_guarded(
    actual: Sequence[float], pred: Sequence[float], min_actual: float = MAPE_MIN_ACTUAL
) -> tuple[float, int, int]:
    """Classic MAPE over buckets with a meaningful actual only.

    Returns (mape, n_used, n_total) so a report can be honest about how much of
    the data the number actually covers.
    """
    rows = _pairs(actual, pred)
    usable = [(a, p) for a, p in rows if a >= min_actual]
    if not usable:
        return math.nan, 0, len(rows)
    value = sum(abs(a - p) / a for a, p in usable) / len(usable)
    return value, len(usable), len(rows)


def bias(actual: Sequence[float], pred: Sequence[float]) -> float:
    """Mean signed error (pred - actual). Positive = systematically over."""
    rows = _pairs(actual, pred)
    if not rows:
        return math.nan
    return sum(p - a for a, p in rows) / len(rows)


def score(actual: Sequence[float], pred: Sequence[float]) -> dict[str, float]:
    value, used, total = mape_guarded(actual, pred)
    rows = _pairs(actual, pred)
    return {
        "n": len(rows),
        "mae": mae(actual, pred),
        "rmse": rmse(actual, pred),
        "wape": wape(actual, pred),
        "smape": smape(actual, pred),
        "mape_guarded": value,
        "mape_coverage": (used / total) if total else math.nan,
        "bias": bias(actual, pred),
        "mean_actual": (sum(a for a, _ in rows) / len(rows)) if rows else math.nan,
    }


def skill_vs(baseline_mae: float, model_mae: float) -> float:
    """Fraction of the benchmark's error removed. Negative = worse than benchmark."""
    if not baseline_mae or math.isnan(baseline_mae):
        return math.nan
    return 1.0 - (model_mae / baseline_mae)
