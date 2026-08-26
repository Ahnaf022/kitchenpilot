"""Rolling-origin backtest.

Why this matters more than it looks
-----------------------------------
The kickoff describes accuracy as something that accumulates once webhooks are
live: predict, wait, compare. That is correct for production monitoring, but it
means you learn nothing about whether the model works until weeks have passed.

Backfill already contains the answer. A rolling-origin backtest replays history
honestly -- at each origin the model is refit using *only* data strictly before
that moment, then asked to forecast forward -- and produces the same MAE/WAPE
numbers the live loop will produce, today, on day one. The live accuracy log
then confirms the backtest rather than being the first evidence of anything.

Leakage discipline
------------------
``fit`` never sees a row at or after the origin. ``predicted_at`` is the origin.
``horizon_minutes`` is recorded per row, because a forecast made 30 minutes out
and one made 7 days out are different products with different error rates, and
averaging them together hides both.
"""
from __future__ import annotations

import pandas as pd

from .buckets import add_time_keys
from .metrics import score_frame, skill_vs

TARGET = "ticket_count"


def rolling_origin(
    buckets: pd.DataFrame,
    model_factory,
    *,
    horizon_days: int = 7,
    step_days: int = 7,
    min_train_days: int = 56,
    origin_hour: int = 4,
) -> pd.DataFrame:
    """Replay history and return one row per (origin, bucket) prediction.

    ``origin_hour`` defaults to 4am local -- forecasts get cut before service,
    which is when a manager would actually look at one.
    """
    df = buckets.sort_values("bucket_start").reset_index(drop=True)
    tz = df["bucket_start"].dt.tz
    start = df["bucket_start"].min()
    end = df["bucket_start"].max()

    first_origin = (start + pd.Timedelta(days=min_train_days)).normalize() + pd.Timedelta(
        hours=origin_hour
    )
    origins = pd.date_range(first_origin, end, freq=f"{step_days}D", tz=tz)

    rows = []
    for origin in origins:
        train = df[df["bucket_start"] < origin]
        # Strictly greater-than. The bucket that starts exactly at the origin is
        # already underway; "predicting" it is a nowcast at best and leakage at
        # worst, and the DB's predictions_no_leakage CHECK would reject the row.
        test = df[
            (df["bucket_start"] > origin)
            & (df["bucket_start"] <= origin + pd.Timedelta(days=horizon_days))
        ]
        if train.empty or test.empty:
            continue
        model = model_factory().fit(train)
        pred = model.predict(test[["location_id", "bucket_start"]].copy())
        pred["actual"] = test[TARGET].to_numpy()
        pred["predicted_at"] = origin
        pred["horizon_minutes"] = (
            (pred["bucket_start"] - origin).dt.total_seconds() // 60
        ).astype(int)
        rows.append(pred)

    if not rows:
        return pd.DataFrame()
    return pd.concat(rows, ignore_index=True)


def horizon_band(minutes: int) -> str:
    h = minutes / 60.0
    if h <= 4:
        return "0-4h"
    if h <= 24:
        return "4-24h"
    if h <= 72:
        return "1-3d"
    return "3-7d"


def report(results: pd.DataFrame, *, open_only: bool = True) -> dict:
    """Summarize a backtest: overall, by horizon band, and by weekday."""
    df = results.copy()
    if open_only and "is_open" in df:
        df = df[df["is_open"]]
    if df.empty:
        return {"overall": {}, "by_horizon": [], "by_dow": []}

    df["horizon_band"] = df["horizon_minutes"].map(horizon_band)
    df = add_time_keys(df)

    by_horizon = [
        {"horizon_band": band, **score_frame(g)}
        for band, g in df.groupby("horizon_band", sort=False)
    ]
    dow_names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    by_dow = [
        {"dow": dow_names[int(d)], **score_frame(g)} for d, g in df.groupby("dow")
    ]
    return {
        "overall": score_frame(df),
        "by_horizon": sorted(by_horizon, key=lambda r: ["0-4h", "4-24h", "1-3d", "3-7d"].index(r["horizon_band"])),
        "by_dow": by_dow,
    }


def compare(candidate: pd.DataFrame, benchmark: pd.DataFrame) -> dict:
    """Head-to-head on the intersection of buckets both models forecast."""
    key = ["location_id", "bucket_start", "predicted_at"]
    merged = candidate.merge(
        benchmark[key + ["pred"]], on=key, how="inner", suffixes=("", "_bench")
    )
    if "is_open" in merged:
        merged = merged[merged["is_open"]]
    if merged.empty:
        return {}
    cand = score_frame(merged)
    bench = score_frame(merged.rename(columns={"pred": "_p", "pred_bench": "pred"}))
    return {
        "candidate": cand,
        "benchmark": bench,
        "mae_skill": skill_vs(bench["mae"], cand["mae"]),
        "wape_skill": skill_vs(bench["wape"], cand["wape"]),
        "verdict": "ship" if cand["mae"] < bench["mae"] else "do NOT ship - benchmark wins",
    }
