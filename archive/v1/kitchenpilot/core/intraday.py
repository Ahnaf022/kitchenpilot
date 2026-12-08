"""Intraday re-forecasting: adjust the rest of today using how today is going.

Read this before using it -- the honest version
===============================================

The idea is obvious and appealing. The seasonal models forecast a *typical*
Friday. They cannot know that this particular Friday is running hot -- weather,
a home game letting out, a competitor closed, or plain randomness. By 2pm the
day itself has told you something: if lunch ran 25% over its own forecast,
maybe dinner will too. And that is the horizon that actually matters
operationally. A forecast made at 4am for tonight is a scheduling tool; a
forecast made at 3pm for 6pm is a "call someone in / cut someone early" tool.

So it was built. **On the synthetic fixture it does not work**, and the
measured reason is worth keeping:

    weight   per-bucket MAE   skill vs plain blend
      0.00       1.6157            +0.00%
      0.05       1.6138            +0.12%   <- optimum, i.e. noise
      0.10       1.6173            -0.10%
      0.15       1.6258            -0.62%
      0.30       1.6721            -3.48%
      0.50       1.7338            -7.31%

What the ratio you observe at 2pm actually contains is *day-level signal plus
counting noise*. On the fixture, day-to-day variation is about 10% while the
sampling noise on a few hours of ticket counts is about 24%, so roughly 85% of
what looks like "today is running hot" is not. Scaling the evening by it makes
the forecast worse, and worse in proportion to how much you trust it.

Two attempts at deriving the weight analytically, both recorded because the
failure is more informative than the feature:

1. A hand-picked constant (0.35-ish): lost by 1.4% at every origin hour.
2. Empirical-Bayes regression -- estimate ``Cov(r-1, R-1) / Var(r-1)`` from
   history, which is the textbook optimal shrinkage of an observed ratio onto
   the quantity it predicts. It returned ~0.5. Variance arithmetic on the
   generator says the true value is ~0.15, and the direct sweep says ~0.05. So
   the estimator was off by 3-10x, in the dangerous direction. De-trending it
   changed nothing. It was removed rather than shipped, because a confident
   wrong number is worse than no number.

What ships instead: the weight is a plain scalar that **defaults to 0.0**, and
``sweep_weight`` measures the right value on real data by direct search. At
0.0 this model is exactly the seasonal blend, so it is safe to leave wired in.

**This conclusion is about the fixture, not about the restaurant.** The
generator's day-level variance is a number invented for testing. A real
restaurant in a college town -- USU football Saturdays, storms, event nights,
finals week -- plausibly has far more day-level variance and far more to gain.
The point of ``sweep_weight`` is that this is a question you answer with real
Square history, in about a minute, instead of arguing about it.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from .models import Forecaster, SeasonalBlend

DEFAULT_SWEEP = (0.0, 0.05, 0.10, 0.15, 0.20, 0.30, 0.50, 0.75)


@dataclass
class IntradayBlend(Forecaster):
    """SeasonalBlend re-anchored on today's closed buckets.

    ``weight`` is how much of the observed to-date deviation carries forward:
    0.0 = ignore today entirely (identical to SeasonalBlend), 1.0 = take it at
    face value. Measure it with ``sweep_weight`` on your own history; do not
    guess it. See this module's docstring for why.

    Leakage is impossible by construction: ``observations`` is passed in
    explicitly rather than read from stored state, and everything at or after
    ``as_of`` is filtered out before use.
    """

    weight: float = 0.0
    trend_weeks: int = 3
    open_threshold: float = 0.25
    # Even at a well-measured weight, one freak lunch should not double the
    # evening forecast.
    clip: tuple[float, float] = (0.55, 1.8)
    name: str = "intraday_blend"
    version: str = "3.0.0"

    _base: SeasonalBlend = field(default=None, repr=False)
    diagnostics: dict = field(default_factory=dict, repr=False)

    def fit(self, hist: pd.DataFrame):
        self._base = SeasonalBlend(
            trend_weeks=self.trend_weeks, open_threshold=self.open_threshold
        ).fit(hist)
        self.diagnostics = dict(self._base.diagnostics)
        self.diagnostics["intraday_weight"] = self.weight
        return self

    def predict(
        self,
        index: pd.DataFrame,
        *,
        as_of: pd.Timestamp | None = None,
        observations: pd.DataFrame | None = None,
    ) -> pd.DataFrame:
        out = self._base.predict(index)
        out["model_name"] = self.name
        out["model_version"] = self.version
        out["intraday_mult"] = 1.0

        if (
            self.weight == 0.0
            or as_of is None
            or observations is None
            or observations.empty
        ):
            return out

        as_of = pd.Timestamp(as_of)
        today = as_of.date()
        obs = observations[
            (observations["bucket_start"].dt.date == today)
            & (observations["bucket_start"] < as_of)
        ].reset_index(drop=True)
        if obs.empty:
            return out

        base_obs = self._base.predict(obs[["location_id", "bucket_start"]].copy())
        open_mask = base_obs["is_open"].to_numpy()
        if not open_mask.any():
            return out

        actual_to_date = float(obs.loc[open_mask, "ticket_count"].sum())
        expected_to_date = float(base_obs.loc[open_mask, "pred"].sum())
        if expected_to_date <= 0:
            return out

        raw = actual_to_date / expected_to_date
        mult = float(np.clip(1.0 + (raw - 1.0) * self.weight, *self.clip))

        today_mask = (out["bucket_start"].dt.date == today).to_numpy()
        for col in ("pred", "pred_lo", "pred_hi"):
            out.loc[today_mask, col] = out.loc[today_mask, col] * mult
        out.loc[today_mask, "intraday_mult"] = mult

        self.diagnostics["last_intraday"] = {
            "as_of": str(as_of),
            "actual_to_date": round(actual_to_date, 1),
            "expected_to_date": round(expected_to_date, 1),
            "raw_ratio": round(raw, 3),
            "weight": self.weight,
            "applied_multiplier": round(mult, 3),
        }
        return out


def sweep_weight(
    buckets: pd.DataFrame,
    *,
    weights: tuple[float, ...] = DEFAULT_SWEEP,
    origin_hours: tuple[int, ...] = (11, 14, 17),
    horizon_hours: int = 6,
    min_train_days: int = 90,
    refit_every_days: int = 7,
    eval_days: int | None = 120,
) -> pd.DataFrame:
    """Direct search for the intraday weight that actually minimizes error.

    No covariance formula, no prior -- replay history at each weight and see.
    Slower than an estimator and immune to being confidently wrong.

    Returns a frame of weight / mae / wape / skill_vs_blend, best first. A
    winner at weight 0.0 means the partial day carries no usable signal for
    this restaurant and the feature should stay off.
    """
    from .backtest import rolling_origin_intraday
    from .metrics import mae, wape

    kw = dict(
        origin_hours=origin_hours,
        horizon_hours=horizon_hours,
        min_train_days=min_train_days,
        refit_every_days=refit_every_days,
        eval_days=eval_days,
    )
    rows = []
    baseline = None
    for w in weights:
        res = rolling_origin_intraday(buckets, lambda w=w: IntradayBlend(weight=w), **kw)
        if res.empty:
            continue
        res = res[res["is_open"]]
        m = mae(res["actual"], res["pred"])
        if w == 0.0 or baseline is None:
            baseline = m
        rows.append({
            "weight": w,
            "n": len(res),
            "mae": m,
            "wape": wape(res["actual"], res["pred"]),
            "skill_vs_blend": 1.0 - (m / baseline) if baseline else float("nan"),
        })
    df = pd.DataFrame(rows)
    return df.sort_values("mae").reset_index(drop=True) if not df.empty else df
