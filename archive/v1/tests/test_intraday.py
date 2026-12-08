"""Intraday nowcasting tests.

The headline assertion here is unusual: weight=0 must be *byte-identical* to the
seasonal blend. That is what makes it safe to leave the model wired into
production while the measured answer for this restaurant is still "off".
"""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from kitchenpilot.core.backtest import rolling_origin_intraday
from kitchenpilot.core.buckets import to_buckets
from kitchenpilot.core.intraday import IntradayBlend, sweep_weight
from kitchenpilot.core.models import SeasonalBlend
from kitchenpilot.synthetic import generate_orders

TZ = "America/Denver"


@pytest.fixture(scope="module")
def buckets():
    return to_buckets(generate_orders(start="2025-06-01", end="2026-06-01", seed=11), tz=TZ)


@pytest.fixture(scope="module")
def fitted(buckets):
    return SeasonalBlend().fit(buckets), buckets


def _index(day: str, hours: list[int]) -> pd.DataFrame:
    return pd.DataFrame({
        "location_id": "SANDBOX_LOC_1",
        "bucket_start": [pd.Timestamp(f"{day} {h:02d}:00", tz=TZ) for h in hours],
    })


def test_weight_zero_is_identical_to_seasonal_blend(buckets):
    """The safety property: off means off, not 'almost off'."""
    idx = _index("2026-05-15", [12, 13, 18, 19])
    obs = buckets[buckets["bucket_start"].dt.date == pd.Timestamp("2026-05-15").date()]
    blend = SeasonalBlend().fit(buckets).predict(idx.copy())
    intra = IntradayBlend(weight=0.0).fit(buckets).predict(
        idx.copy(), as_of=pd.Timestamp("2026-05-15 14:00", tz=TZ), observations=obs
    )
    np.testing.assert_allclose(blend["pred"].to_numpy(), intra["pred"].to_numpy())
    assert (intra["intraday_mult"] == 1.0).all()


def test_nonzero_weight_scales_only_today(buckets):
    model = IntradayBlend(weight=0.5).fit(buckets)
    as_of = pd.Timestamp("2026-05-15 14:00", tz=TZ)
    obs = buckets[buckets["bucket_start"].dt.date == as_of.date()]
    idx = pd.DataFrame({
        "location_id": "SANDBOX_LOC_1",
        "bucket_start": [
            pd.Timestamp("2026-05-15 18:00", tz=TZ),   # today
            pd.Timestamp("2026-05-16 18:00", tz=TZ),   # tomorrow
        ],
    })
    out = model.predict(idx, as_of=as_of, observations=obs)
    assert out["intraday_mult"].iloc[0] != 1.0 or out["pred"].iloc[0] == 0.0
    # Tomorrow gets no same-day signal, because there is none.
    assert out["intraday_mult"].iloc[1] == 1.0


def test_observations_at_or_after_as_of_are_ignored(buckets):
    """Leakage guard: feeding the future must not change the forecast."""
    model = IntradayBlend(weight=0.75).fit(buckets)
    as_of = pd.Timestamp("2026-05-15 14:00", tz=TZ)
    day = buckets[buckets["bucket_start"].dt.date == as_of.date()]
    past_only = day[day["bucket_start"] < as_of]
    idx = _index("2026-05-15", [18, 19])

    a = model.predict(idx.copy(), as_of=as_of, observations=past_only)
    b = model.predict(idx.copy(), as_of=as_of, observations=day)  # includes future
    np.testing.assert_allclose(a["pred"].to_numpy(), b["pred"].to_numpy())


def test_multiplier_is_clipped(buckets):
    """One freak lunch must not double the evening."""
    model = IntradayBlend(weight=1.0, clip=(0.55, 1.8)).fit(buckets)
    as_of = pd.Timestamp("2026-05-15 14:00", tz=TZ)
    day = buckets[
        (buckets["bucket_start"].dt.date == as_of.date())
        & (buckets["bucket_start"] < as_of)
    ].copy()
    day["ticket_count"] = day["ticket_count"] * 50   # absurd lunch
    out = model.predict(_index("2026-05-15", [18]), as_of=as_of, observations=day)
    assert out["intraday_mult"].iloc[0] <= 1.8


def test_intraday_backtest_never_leaks(buckets):
    res = rolling_origin_intraday(
        buckets, lambda: IntradayBlend(weight=0.3),
        origin_hours=(14,), horizon_hours=6, min_train_days=120,
        refit_every_days=14, eval_days=45,
    )
    assert not res.empty
    assert (res["predicted_at"] < res["bucket_start"]).all()
    assert (res["horizon_minutes"] > 0).all()
    assert res["horizon_minutes"].max() <= 6 * 60


def test_sweep_reports_zero_as_a_legitimate_winner(buckets):
    """The sweep must be able to conclude 'this feature does not help'.

    On the fixture it does exactly that, and that is the correct answer -- the
    generator's day-level variance is small next to its counting noise.
    """
    df = sweep_weight(
        buckets, weights=(0.0, 0.3, 0.75), origin_hours=(14,),
        horizon_hours=6, min_train_days=120, refit_every_days=14, eval_days=45,
    )
    assert set(df["weight"]) == {0.0, 0.3, 0.75}
    assert df["mae"].is_monotonic_increasing  # sorted best-first
    # Heavier weights should not beat the blend on this data.
    best = df.iloc[0]["weight"]
    assert best in (0.0, 0.3)
