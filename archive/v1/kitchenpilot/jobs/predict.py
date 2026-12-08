"""Generate and log forecasts.

The contract this job enforces: a prediction is written *before* the window it
forecasts, exactly once, and is never rewritten. ``predicted_at`` is stamped at
generation time and the database rejects any row where it is not strictly
earlier than ``bucket_start``.

Both the candidate model and the seasonal-naive benchmark are logged on every
run. That costs almost nothing and means the "did the model actually help?"
question is answerable from production data, not just from a backtest.
"""
from __future__ import annotations

import datetime as dt
import logging

import pandas as pd

from ..adapters import db
from ..config import SETTINGS
from ..core.intraday import IntradayBlend
from ..core.models import SeasonalBlend, SeasonalNaive

log = logging.getLogger(__name__)


def build_index(
    location_id: str, start: pd.Timestamp, end: pd.Timestamp, minutes: int
) -> pd.DataFrame:
    grid = pd.date_range(
        start.tz_convert("UTC"), end.tz_convert("UTC"), freq=f"{minutes}min", inclusive="left"
    ).tz_convert(SETTINGS.timezone)
    return pd.DataFrame({"location_id": location_id, "bucket_start": grid})


def run(
    location_id: str | None = None,
    *,
    horizon_days: int = 7,
    history: pd.DataFrame | None = None,
    now: pd.Timestamp | None = None,
    persist: bool = True,
    models: tuple | None = None,
) -> pd.DataFrame:
    location_id = location_id or SETTINGS.square_location_id
    tz = SETTINGS.timezone
    mins = SETTINGS.bucket_minutes
    now = now or pd.Timestamp.now(tz=tz)
    predicted_at = now.floor("min")

    hist = history if history is not None else db.load_buckets(location_id)
    if hist is None or hist.empty:
        log.warning("no history for %s; nothing to predict", location_id)
        return pd.DataFrame()

    # Never let the forecast window overlap the current, still-filling bucket:
    # its actual is not final, and a prediction for it would not be a forecast.
    start = (predicted_at.ceil(f"{mins}min"))
    if start <= predicted_at:
        start = start + pd.Timedelta(minutes=mins)
    end = start + pd.Timedelta(days=horizon_days)
    index = build_index(location_id, start, end, mins)

    if models is None:
        # The candidate and the benchmark always run together, so "did the
        # model actually help?" stays answerable from production data.
        models = [SeasonalBlend, SeasonalNaive]
        if SETTINGS.intraday_weight > 0:
            models.append(lambda: IntradayBlend(weight=SETTINGS.intraday_weight))

    out = []
    for factory in models:
        model = factory().fit(hist)
        # Every model accepts as_of/observations; only the nowcaster uses them,
        # so all three are generated at an identical origin.
        pred = model.predict(index.copy(), as_of=predicted_at, observations=hist)
        frame = pd.DataFrame({
            "location_id": pred["location_id"],
            "bucket_start": pred["bucket_start"],
            "bucket_minutes": mins,
            "model_name": pred["model_name"],
            "model_version": pred["model_version"],
            "predicted_at": predicted_at,
            "horizon_minutes": (
                (pred["bucket_start"] - predicted_at).dt.total_seconds() // 60
            ).astype(int),
            "yhat_tickets": pred["pred"].astype(float),
            "yhat_items": None,
            "yhat_lo": pred.get("pred_lo", pred["pred"]).astype(float),
            "yhat_hi": pred.get("pred_hi", pred["pred"]).astype(float),
            "is_open": pred.get("is_open", True),
        })
        out.append(frame)
        if isinstance(model, SeasonalBlend):
            log.info("blend diagnostics: %s", model.diagnostics)

    result = pd.concat(out, ignore_index=True)
    if persist:
        n = db.write_predictions(result)
        log.info("logged %d predictions for %s", n, location_id)
    return result
