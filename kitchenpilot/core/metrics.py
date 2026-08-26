"""Forecast error metrics, chosen for count data that is often near zero.

On MAPE
-------
The kickoff asked for MAE/MAPE. MAE is kept as the headline. MAPE is computed
but deliberately *guarded*, because it is close to useless on this dataset and
using it unguarded would produce a number that looks catastrophic while the
forecast is fine:

  - It divides by the actual. A 2:30pm Tuesday bucket with 1 real ticket and a
    forecast of 2 scores 100% error. Twenty such buckets drown out a perfectly
    forecast dinner rush.
  - It is asymmetric: over-forecasting is capped at nothing, under-forecasting
    caps at 100%. A model can lower its MAPE just by predicting low, which is
    exactly the wrong bias for staffing.
  - It is undefined at actual = 0, and this series is full of zeros by design.

WAPE (= sum|error| / sum|actual|) is the percentage metric that actually works
here: it aggregates before dividing, so the dinner rush dominates the number
the way it dominates the kitchen. It is the one to quote to a GM.

BIAS is tracked separately and matters as much as magnitude. Being off by 3
tickets in both directions is noise; being under by 3 every single Friday is a
staffing failure with a systematic cause.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

MAPE_MIN_ACTUAL = 5.0  # below this, MAPE is noise; excluded and reported as such.


def _arr(x) -> np.ndarray:
    return np.asarray(x, dtype="float64")


def mae(actual, pred) -> float:
    a, p = _arr(actual), _arr(pred)
    return float(np.mean(np.abs(a - p))) if a.size else float("nan")


def rmse(actual, pred) -> float:
    a, p = _arr(actual), _arr(pred)
    return float(np.sqrt(np.mean((a - p) ** 2))) if a.size else float("nan")


def wape(actual, pred) -> float:
    """Weighted absolute percentage error. Stable when actuals hit zero."""
    a, p = _arr(actual), _arr(pred)
    denom = np.sum(np.abs(a))
    if denom == 0:
        return float("nan")
    return float(np.sum(np.abs(a - p)) / denom)


def smape(actual, pred) -> float:
    a, p = _arr(actual), _arr(pred)
    denom = (np.abs(a) + np.abs(p)) / 2.0
    mask = denom > 0
    if not mask.any():
        return float("nan")
    return float(np.mean(np.abs(a[mask] - p[mask]) / denom[mask]))


def mape_guarded(actual, pred, min_actual: float = MAPE_MIN_ACTUAL) -> tuple[float, int, int]:
    """Classic MAPE, but only over buckets with a meaningful actual.

    Returns (mape, n_used, n_total) so the report can be honest about how much
    of the data the number actually covers.
    """
    a, p = _arr(actual), _arr(pred)
    mask = a >= min_actual
    if not mask.any():
        return float("nan"), 0, int(a.size)
    val = float(np.mean(np.abs(a[mask] - p[mask]) / a[mask]))
    return val, int(mask.sum()), int(a.size)


def bias(actual, pred) -> float:
    """Mean signed error (pred - actual). Positive = systematically over."""
    a, p = _arr(actual), _arr(pred)
    return float(np.mean(p - a)) if a.size else float("nan")


def score_frame(df: pd.DataFrame, actual_col: str = "actual", pred_col: str = "pred") -> dict:
    a, p = df[actual_col], df[pred_col]
    m, n_used, n_total = mape_guarded(a, p)
    return {
        "n": int(len(df)),
        "mae": mae(a, p),
        "rmse": rmse(a, p),
        "wape": wape(a, p),
        "smape": smape(a, p),
        "mape_guarded": m,
        "mape_coverage": (n_used / n_total) if n_total else float("nan"),
        "bias": bias(a, p),
        "mean_actual": float(pd.to_numeric(a).mean()) if len(df) else float("nan"),
    }


def skill_vs(baseline_mae: float, model_mae: float) -> float:
    """Fraction of the benchmark's error removed. Negative = worse than benchmark."""
    if not baseline_mae or np.isnan(baseline_mae):
        return float("nan")
    return float(1.0 - (model_mae / baseline_mae))
