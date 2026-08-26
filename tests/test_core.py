from __future__ import annotations

import datetime as dt

import numpy as np
import pandas as pd
import pytest

from kitchenpilot.adapters.normalize import normalize_order, normalize_orders
from kitchenpilot.adapters.webhooks import compute_signature, is_valid_signature
from kitchenpilot.calendar_usu import usu_phase
from kitchenpilot.core import metrics
from kitchenpilot.core.backtest import rolling_origin
from kitchenpilot.core.buckets import learn_open_hours, to_buckets
from kitchenpilot.core.models import SeasonalBlend, SeasonalNaive, _shrink
from kitchenpilot.synthetic import generate_orders

TZ = "America/Denver"


# -- buckets ---------------------------------------------------------------
def test_buckets_zero_fill_and_created_at():
    """Empty windows must exist as zeros, and demand lands at created_at."""
    orders = pd.DataFrame([
        {"order_id": "a", "location_id": "L", "item_qty": 2.0, "net_amount_cents": 100,
         "created_at": pd.Timestamp("2026-03-02 18:05", tz=TZ)},
        {"order_id": "b", "location_id": "L", "item_qty": 1.0, "net_amount_cents": 50,
         "created_at": pd.Timestamp("2026-03-02 18:40", tz=TZ)},
        {"order_id": "c", "location_id": "L", "item_qty": 1.0, "net_amount_cents": 50,
         "created_at": pd.Timestamp("2026-03-02 20:10", tz=TZ)},
    ])
    b = to_buckets(orders, bucket_minutes=30, tz=TZ)
    # 18:00 -> 20:00 inclusive = 5 buckets, three of which are empty.
    assert len(b) == 5
    assert b["ticket_count"].tolist() == [1, 1, 0, 0, 1]
    assert (b["bucket_start"].dt.minute.isin([0, 30])).all()


def test_buckets_survive_dst_transition():
    """US DST spring-forward. The grid must not gain or drop an hour."""
    orders = pd.DataFrame([
        {"order_id": "a", "location_id": "L", "item_qty": 1.0, "net_amount_cents": 1,
         "created_at": pd.Timestamp("2026-03-08 00:30", tz=TZ)},
        {"order_id": "b", "location_id": "L", "item_qty": 1.0, "net_amount_cents": 1,
         "created_at": pd.Timestamp("2026-03-08 05:30", tz=TZ)},
    ])
    b = to_buckets(orders, bucket_minutes=30, tz=TZ)
    deltas = b["bucket_start"].diff().dropna().unique()
    assert list(deltas) == [pd.Timedelta(minutes=30)]


def test_learn_open_hours_finds_the_dead_slots():
    orders = generate_orders(start="2025-09-01", end="2025-12-01", seed=3)
    b = to_buckets(orders, tz=TZ)
    hours = learn_open_hours(b, threshold=0.25)
    # 4am is never open; 7pm Friday always is.
    assert not hours[(hours["dow"] == 4) & (hours["tod"] == 240)]["is_open"].iloc[0]
    assert hours[(hours["dow"] == 4) & (hours["tod"] == 1140)]["is_open"].iloc[0]


# -- metrics ---------------------------------------------------------------
def test_mape_is_unstable_at_low_volume_and_wape_is_not():
    """The reason MAPE is guarded in this repo, expressed as a test."""
    actual = np.array([1, 1, 2, 40, 38])   # four dead slots, one real rush
    pred = np.array([2, 2, 1, 41, 39])     # rush is forecast nearly perfectly
    raw_mape = np.mean(np.abs(actual - pred) / actual)
    assert raw_mape > 0.4                  # looks like a disaster
    assert metrics.wape(actual, pred) < 0.07  # is in fact excellent
    guarded, n_used, n_total = metrics.mape_guarded(actual, pred)
    assert n_used == 2 and n_total == 5
    assert guarded < 0.05


def test_wape_handles_all_zero_actuals_without_dividing_by_zero():
    assert np.isnan(metrics.wape([0, 0, 0], [1, 2, 3]))


def test_bias_is_signed():
    assert metrics.bias([10, 10], [8, 8]) == pytest.approx(-2.0)
    assert metrics.bias([10, 10], [12, 12]) == pytest.approx(2.0)


# -- shrinkage -------------------------------------------------------------
def test_shrinkage_distrusts_thin_evidence():
    """One year of history should barely move a month-of-year multiplier."""
    one_year = _shrink(2.0, n=1, k=2.0)
    four_years = _shrink(2.0, n=4, k=2.0)
    assert 1.0 < one_year < four_years < 2.0
    assert one_year == pytest.approx(1.333, abs=1e-3)


def test_shrinkage_is_identity_for_no_effect():
    assert _shrink(1.0, n=100, k=2.0) == pytest.approx(1.0)


# -- calendar --------------------------------------------------------------
def test_usu_phase_transitions():
    assert usu_phase(dt.date(2026, 3, 2)) == "in_session"
    assert usu_phase(dt.date(2026, 3, 11)) == "break"        # spring break
    assert usu_phase(dt.date(2026, 4, 24)) == "finals"
    assert usu_phase(dt.date(2026, 6, 15)) == "summer"


# -- normalize -------------------------------------------------------------
def test_normalize_handles_string_quantities_and_missing_money():
    order = {
        "id": "O1", "location_id": "L", "version": 3, "state": "COMPLETED",
        "source": {"name": "Square Kiosk"},
        "created_at": "2026-03-02T18:05:00Z",
        "line_items": [{"quantity": "2"}, {"quantity": "1"}],
    }
    row = normalize_order(order)
    assert row["item_qty"] == 3.0
    assert row["line_item_count"] == 2
    assert row["net_amount_cents"] == 0
    assert row["version"] == 3
    assert row["source_name"] == "Square Kiosk"


def test_canceled_orders_are_not_demand():
    orders = [
        {"id": "A", "location_id": "L", "state": "COMPLETED",
         "created_at": "2026-03-02T18:05:00Z", "line_items": [{"quantity": "1"}]},
        {"id": "B", "location_id": "L", "state": "CANCELED",
         "created_at": "2026-03-02T18:06:00Z", "line_items": [{"quantity": "1"}]},
    ]
    df = normalize_orders(orders)
    assert df["order_id"].tolist() == ["A"]


# -- webhook signature -----------------------------------------------------
def test_signature_roundtrip_and_rejection():
    url, key = "https://kp.example.com/webhooks/square", "sig_key_abc"
    body = b'{"event_id":"e1","type":"order.created"}'
    sig = compute_signature(url, body, key)
    assert is_valid_signature(url, body, key, sig)
    # Any drift in URL, body or key must fail.
    assert not is_valid_signature(url + "/", body, key, sig)
    assert not is_valid_signature(url, body + b" ", key, sig)
    assert not is_valid_signature(url, body, "wrong", sig)
    assert not is_valid_signature(url, body, key, None)


# -- models / backtest -----------------------------------------------------
@pytest.fixture(scope="module")
def buckets():
    return to_buckets(generate_orders(start="2025-06-01", end="2026-08-01", seed=7), tz=TZ)


def test_backtest_never_leaks(buckets):
    """Every prediction must have been made strictly before its window."""
    res = rolling_origin(buckets, lambda: SeasonalNaive(), min_train_days=120, step_days=14)
    assert not res.empty
    assert (res["predicted_at"] < res["bucket_start"]).all()
    assert (res["horizon_minutes"] > 0).all()


def test_blend_beats_seasonal_naive(buckets):
    """The bar the kickoff's baseline has to clear to be worth shipping."""
    kw = dict(min_train_days=120, step_days=14, horizon_days=7)
    naive = rolling_origin(buckets, lambda: SeasonalNaive(), **kw)
    blend = rolling_origin(buckets, lambda: SeasonalBlend(), **kw)
    key = ["location_id", "bucket_start", "predicted_at"]
    m = blend.merge(naive[key + ["pred"]], on=key, suffixes=("", "_n"))
    m = m[m["is_open"]]
    mae_blend = metrics.mae(m["actual"], m["pred"])
    mae_naive = metrics.mae(m["actual"], m["pred_n"])
    assert mae_blend < mae_naive


def test_blend_predicts_zero_when_closed(buckets):
    model = SeasonalBlend().fit(buckets)
    idx = pd.DataFrame({
        "location_id": "SANDBOX_LOC_1",
        "bucket_start": [pd.Timestamp("2026-08-05 03:00", tz=TZ)],
    })
    assert model.predict(idx)["pred"].iloc[0] == 0.0


def test_blend_is_not_wildly_biased(buckets):
    res = rolling_origin(buckets, lambda: SeasonalBlend(), min_train_days=120, step_days=14)
    res = res[res["is_open"]]
    # Systematic under-forecasting is a staffing failure, not just noise.
    assert abs(metrics.bias(res["actual"], res["pred"])) < 0.75
