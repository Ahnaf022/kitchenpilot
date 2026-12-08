"""Baseline forecasters.

Ship order is deliberate:

  1. ``SeasonalNaive`` -- "same weekday, same slot, last week". This is the
     benchmark, and it is a genuinely hard one. Most restaurant "AI forecasts"
     never actually beat it; they just never measured against it. Nothing in
     this repo gets promoted without clearing this bar.

  2. ``SeasonalBlend`` -- the model the kickoff specified: a long-term
     day-of-week/time-of-day profile, multiplicatively adjusted by calendar
     context and recent trend, so recent data *bends* the long-run pattern
     rather than replacing it.

Why medians, not means
----------------------
The point forecast that minimizes MAE is the conditional median, not the mean.
Since MAE is the headline metric, medians are not just a robustness nicety --
they are the estimator matched to the loss function. A single 40-top catering
pickup should not permanently raise every future Tuesday.

Why multipliers are shrunk
--------------------------
With roughly one year of history there is exactly *one* observation of
"November". Taking November's raw ratio at face value is fitting noise and
calling it seasonality. Every multiplier is therefore pulled toward 1.0 by a
weight of n / (n + k): thin evidence barely moves the forecast, thick evidence
moves it a lot. As history accumulates the same code automatically trusts the
seasonality more, with no changes.

Why USU phase is fit before month-of-year
-----------------------------------------
They are heavily collinear in Logan -- "January" and "spring semester starts"
are nearly the same event. Fitting them independently double-counts the effect.
The academic-calendar phase is fit first because it is the more causal
variable, and month-of-year is then fit on what the phase left unexplained.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from ..calendar_usu import annotate
from .buckets import add_time_keys, learn_open_hours

TARGET = "ticket_count"


def _shrink(raw_ratio: float, n: float, k: float) -> float:
    """Pull a multiplicative ratio toward 1.0 in proportion to evidence."""
    if not np.isfinite(raw_ratio) or raw_ratio <= 0:
        return 1.0
    w = float(n) / (float(n) + float(k))
    return 1.0 + (raw_ratio - 1.0) * w


def _prep(buckets: pd.DataFrame) -> pd.DataFrame:
    df = add_time_keys(buckets)
    cal = annotate(pd.Series(df["date"].values))
    for c in ["usu_phase", "is_holiday", "holiday", "is_term_first_week"]:
        df[c] = cal[c].values
    return df


class Forecaster:
    name = "abstract"
    version = "0"

    def fit(self, hist: pd.DataFrame):  # pragma: no cover - interface
        raise NotImplementedError

    def predict(
        self,
        index: pd.DataFrame,
        *,
        as_of: pd.Timestamp | None = None,
        observations: pd.DataFrame | None = None,
    ) -> pd.DataFrame:  # pragma: no cover
        """``as_of`` / ``observations`` carry same-day information for models
        that nowcast. Models that don't accept and ignore them, so every model
        is callable through one interface and the backtest can score them at
        identical origins."""
        raise NotImplementedError


@dataclass
class SeasonalNaive(Forecaster):
    """Benchmark: the value from ``lag_weeks`` ago at the same weekday+slot."""

    lag_weeks: int = 1
    open_threshold: float = 0.25
    name: str = "seasonal_naive"
    version: str = "1.0.0"
    _lookup: dict = field(default_factory=dict, repr=False)
    _fallback: dict = field(default_factory=dict, repr=False)
    _open: pd.DataFrame = field(default=None, repr=False)

    def fit(self, hist: pd.DataFrame):
        df = _prep(hist)
        self._lookup = {
            (r.date, r.tod): float(getattr(r, TARGET))
            for r in df.itertuples(index=False)
        }
        # If the same slot a week ago is missing (closed for a holiday, gap in
        # backfill), fall back to the median for that weekday+slot.
        self._fallback = (
            df.groupby(["dow", "tod"])[TARGET].median().to_dict()
        )
        # Learned the same way as the blend, so both models are scored over an
        # identical set of open buckets and the comparison is apples-to-apples.
        self._open = learn_open_hours(hist, self.open_threshold)
        return self

    def predict(self, index: pd.DataFrame, *, as_of=None, observations=None) -> pd.DataFrame:
        df = _prep(index)
        lag = pd.Timedelta(weeks=self.lag_weeks)
        preds = []
        for r in df.itertuples(index=False):
            key = ((pd.Timestamp(r.date) - lag).date(), r.tod)
            v = self._lookup.get(key)
            if v is None:
                v = self._fallback.get((r.dow, r.tod), 0.0)
            preds.append(float(v))
        df = df.merge(self._open[["dow", "tod", "is_open"]], on=["dow", "tod"], how="left")
        is_open = df["is_open"].fillna(False).to_numpy()
        out = index.copy()
        out["pred"] = np.where(is_open, np.clip(preds, 0, None), 0.0)
        out["pred_lo"] = out["pred"]
        out["pred_hi"] = out["pred"]
        out["is_open"] = is_open
        out["model_name"] = self.name
        out["model_version"] = self.version
        return out


@dataclass
class SeasonalBlend(Forecaster):
    """Long-run profile x calendar context x recent trend."""

    trend_weeks: int = 3
    open_threshold: float = 0.25
    trend_clip: tuple[float, float] = (0.6, 1.6)
    # Shrinkage strengths. Larger k = more skeptical of that signal.
    k_phase: float = 30.0     # units: days observed in the phase
    k_month: float = 2.0      # units: distinct years observed for the month
    k_trend: float = 20.0     # units: open buckets in the trend window
    name: str = "seasonal_blend"
    version: str = "1.0.0"

    _profile: pd.DataFrame = field(default=None, repr=False)
    _profile_dow_hour: dict = field(default_factory=dict, repr=False)
    _global_median: float = field(default=0.0, repr=False)
    _open: pd.DataFrame = field(default=None, repr=False)
    _phase_mult: dict = field(default_factory=dict, repr=False)
    _month_mult: dict = field(default_factory=dict, repr=False)
    _holiday_mult: dict = field(default_factory=dict, repr=False)
    _trend_mult: dict = field(default_factory=dict, repr=False)
    _resid_q: tuple = field(default=(0.6, 1.5), repr=False)
    diagnostics: dict = field(default_factory=dict, repr=False)

    # -- fit ------------------------------------------------------------
    def fit(self, hist: pd.DataFrame):
        df = _prep(hist)

        # 1. Service hours, learned rather than declared.
        self._open = learn_open_hours(hist, self.open_threshold)
        df = df.merge(self._open[["dow", "tod", "is_open"]], on=["dow", "tod"], how="left")
        df["is_open"] = df["is_open"].fillna(False)
        open_df = df[df["is_open"]].copy()
        if open_df.empty:
            open_df = df.copy()

        # 2. Long-run profile (median minimizes MAE).
        self._profile = (
            open_df.groupby(["dow", "tod"], as_index=False)[TARGET]
            .median()
            .rename(columns={TARGET: "base"})
        )
        open_df["hour"] = open_df["tod"] // 60
        self._profile_dow_hour = (
            open_df.groupby(["dow", "hour"])[TARGET].median().to_dict()
        )
        self._global_median = float(open_df[TARGET].median())

        open_df = open_df.merge(self._profile, on=["dow", "tod"], how="left")
        open_df["base"] = open_df["base"].fillna(self._global_median)

        # 3. USU academic-calendar phase, fit first (more causal, less collinear).
        self._phase_mult = {}
        for phase, g in open_df.groupby("usu_phase"):
            n_days = g["date"].nunique()
            denom = g["base"].sum()
            raw = (g[TARGET].sum() / denom) if denom > 0 else 1.0
            self._phase_mult[phase] = _shrink(raw, n_days, self.k_phase)
        open_df["m_phase"] = open_df["usu_phase"].map(self._phase_mult).fillna(1.0)

        # 4. Month-of-year, fit on the residual the phase did not explain.
        self._month_mult = {}
        for month, g in open_df.groupby("month"):
            n_years = g["year"].nunique()
            denom = (g["base"] * g["m_phase"]).sum()
            raw = (g[TARGET].sum() / denom) if denom > 0 else 1.0
            self._month_mult[month] = _shrink(raw, n_years, self.k_month)
        open_df["m_month"] = open_df["month"].map(self._month_mult).fillna(1.0)

        # 5. Named holidays, on the remaining residual.
        self._holiday_mult = {}
        for hol, g in open_df[open_df["holiday"].notna()].groupby("holiday"):
            n_obs = g["date"].nunique()
            denom = (g["base"] * g["m_phase"] * g["m_month"]).sum()
            raw = (g[TARGET].sum() / denom) if denom > 0 else 1.0
            self._holiday_mult[hol] = _shrink(raw, n_obs, 2.0)

        # 6. Recent trend, per weekday, from the tail of history only.
        cutoff = df["bucket_start"].max() - pd.Timedelta(weeks=self.trend_weeks)
        recent = open_df[open_df["bucket_start"] > cutoff]
        self._trend_mult = {}
        if not recent.empty:
            g_all = recent
            denom_all = (g_all["base"] * g_all["m_phase"] * g_all["m_month"]).sum()
            raw_all = (g_all[TARGET].sum() / denom_all) if denom_all > 0 else 1.0
            global_trend = _shrink(raw_all, len(g_all), self.k_trend)
            for dow, g in recent.groupby("dow"):
                denom = (g["base"] * g["m_phase"] * g["m_month"]).sum()
                raw = (g[TARGET].sum() / denom) if denom > 0 else 1.0
                # Blend the weekday-specific trend toward the all-days trend so
                # three Mondays cannot define Monday forever.
                dow_trend = _shrink(raw, len(g), self.k_trend)
                self._trend_mult[int(dow)] = float(
                    np.clip(0.5 * dow_trend + 0.5 * global_trend, *self.trend_clip)
                )
            self._trend_mult["__global__"] = float(np.clip(global_trend, *self.trend_clip))

        # 7. Empirical spread, for prediction intervals.
        fitted = self._apply(open_df)
        ratio = np.where(fitted > 0, open_df[TARGET] / np.maximum(fitted, 1e-9), 1.0)
        self._resid_q = (
            float(np.nanquantile(ratio, 0.10)),
            float(np.nanquantile(ratio, 0.90)),
        )

        self.diagnostics = {
            "history_days": int(df["date"].nunique()),
            "history_years_span": round(
                (df["bucket_start"].max() - df["bucket_start"].min()).days / 365.25, 2
            ),
            "open_slots": int(self._open["is_open"].sum()),
            "phase_multipliers": {k: round(v, 3) for k, v in self._phase_mult.items()},
            "month_multipliers": {int(k): round(v, 3) for k, v in self._month_mult.items()},
            "holiday_multipliers": {k: round(v, 3) for k, v in self._holiday_mult.items()},
            "trend_multipliers": {
                (int(k) if k != "__global__" else k): round(v, 3)
                for k, v in self._trend_mult.items()
            },
        }
        return self

    # -- predict --------------------------------------------------------
    def _base_for(self, dow: int, tod: int) -> float:
        row = self._profile[(self._profile["dow"] == dow) & (self._profile["tod"] == tod)]
        if len(row):
            return float(row["base"].iloc[0])
        v = self._profile_dow_hour.get((dow, tod // 60))
        return float(v) if v is not None else float(self._global_median)

    def _apply(self, df: pd.DataFrame) -> np.ndarray:
        base = df["base"] if "base" in df else pd.Series(
            [self._base_for(r.dow, r.tod) for r in df.itertuples(index=False)],
            index=df.index,
        )
        m_phase = df["usu_phase"].map(self._phase_mult).fillna(1.0)
        m_month = df["month"].map(self._month_mult).fillna(1.0)
        m_hol = df["holiday"].map(self._holiday_mult).fillna(1.0)
        m_trend = df["dow"].map(self._trend_mult).fillna(
            self._trend_mult.get("__global__", 1.0)
        )
        return np.clip(base * m_phase * m_month * m_hol * m_trend, 0, None).to_numpy()

    def predict(self, index: pd.DataFrame, *, as_of=None, observations=None) -> pd.DataFrame:
        df = _prep(index)
        df = df.merge(self._open[["dow", "tod", "is_open"]], on=["dow", "tod"], how="left")
        df["is_open"] = df["is_open"].fillna(False)
        yhat = self._apply(df)
        # Closed slots forecast exactly zero; predicting staffing demand into a
        # closed window is noise that also poisons the error metrics.
        yhat = np.where(df["is_open"].to_numpy(), yhat, 0.0)

        out = index.copy()
        out["pred"] = yhat
        out["pred_lo"] = np.clip(yhat * self._resid_q[0], 0, None)
        out["pred_hi"] = np.clip(yhat * self._resid_q[1], 0, None)
        out["is_open"] = df["is_open"].to_numpy()
        out["model_name"] = self.name
        out["model_version"] = self.version
        return out


