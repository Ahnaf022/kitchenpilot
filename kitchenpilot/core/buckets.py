"""Normalized orders -> a gap-free fixed-interval volume time series.

Two decisions worth defending here:

1. We bucket on ``created_at``, not ``closed_at`` or payment time.
   Rush is a *kitchen load* phenomenon: it starts when the ticket fires, not
   when the guest eventually settles up. ``closed_at`` in Square also lags in
   ways that are well documented in their own developer forums, and a table
   that sits open for 40 minutes would land its demand in the wrong bucket.
   ``payment.updated`` is still ingested -- it is used to confirm/finalize an
   order, not to place it in time.

2. The grid is completed with explicit zeros.
   If you only store buckets that had orders, the model never learns that
   2:30pm Tuesday is dead, and -- worse -- the accuracy log silently drops
   every over-prediction into an empty window, which flatters the error rate.
   Zero-filling is what makes the MAE honest.
"""
from __future__ import annotations

import pandas as pd

ORDER_COLUMNS = [
    "order_id",
    "location_id",
    "created_at",
    "item_qty",
    "net_amount_cents",
]


def to_buckets(
    orders: pd.DataFrame,
    *,
    bucket_minutes: int = 30,
    tz: str = "America/Denver",
    start: pd.Timestamp | None = None,
    end: pd.Timestamp | None = None,
) -> pd.DataFrame:
    """Aggregate order rows into a complete, zero-filled bucket series.

    Parameters
    ----------
    orders : DataFrame with at least ``ORDER_COLUMNS``. ``created_at`` may be
        naive-UTC, tz-aware, or strings; it is coerced to UTC then localized.

    Returns
    -------
    DataFrame indexed 0..n with columns:
        location_id, bucket_start (tz-aware local), ticket_count,
        item_qty, net_amount_cents
    """
    freq = f"{bucket_minutes}min"

    if orders.empty:
        return pd.DataFrame(
            columns=["location_id", "bucket_start", "ticket_count", "item_qty", "net_amount_cents"]
        )

    df = orders.copy()
    ts = pd.to_datetime(df["created_at"], utc=True, format="mixed")
    df["bucket_start"] = ts.dt.tz_convert(tz).dt.floor(freq)

    grouped = (
        df.groupby(["location_id", "bucket_start"], as_index=False)
        .agg(
            ticket_count=("order_id", "nunique"),
            item_qty=("item_qty", "sum"),
            net_amount_cents=("net_amount_cents", "sum"),
        )
        .sort_values(["location_id", "bucket_start"])
    )

    frames = []
    for loc, g in grouped.groupby("location_id", sort=True):
        lo = start.tz_convert(tz) if start is not None else g["bucket_start"].min()
        hi = end.tz_convert(tz) if end is not None else g["bucket_start"].max()
        # DST-safe: build the grid in UTC, then convert back to local.
        grid_utc = pd.date_range(
            lo.tz_convert("UTC"), hi.tz_convert("UTC"), freq=freq, inclusive="both"
        )
        grid = pd.DataFrame({"bucket_start": grid_utc.tz_convert(tz)})
        grid["location_id"] = loc
        merged = grid.merge(g, on=["location_id", "bucket_start"], how="left")
        merged[["ticket_count", "item_qty", "net_amount_cents"]] = merged[
            ["ticket_count", "item_qty", "net_amount_cents"]
        ].fillna(0)
        frames.append(merged)

    out = pd.concat(frames, ignore_index=True)
    out["ticket_count"] = out["ticket_count"].astype(int)
    out["net_amount_cents"] = out["net_amount_cents"].astype("int64")
    return out[
        ["location_id", "bucket_start", "ticket_count", "item_qty", "net_amount_cents"]
    ].sort_values(["location_id", "bucket_start"]).reset_index(drop=True)


def add_time_keys(buckets: pd.DataFrame) -> pd.DataFrame:
    """Attach the seasonal keys every model in this repo indexes on."""
    df = buckets.copy()
    bs = df["bucket_start"]
    df["date"] = bs.dt.date
    df["dow"] = bs.dt.dayofweek          # 0 = Monday
    df["tod"] = bs.dt.hour * 60 + bs.dt.minute
    df["month"] = bs.dt.month
    df["iso_week"] = bs.dt.isocalendar().week.astype(int)
    df["year"] = bs.dt.year
    return df


def learn_open_hours(buckets: pd.DataFrame, threshold: float = 0.25) -> pd.DataFrame:
    """Infer service hours from the data instead of hardcoding them.

    Hours change (summer hours, a new late-night push, a slow Monday getting
    cut). Hardcoding them means the accuracy report quietly rots. We instead
    call a (dow, tod) slot "open" when at least ``threshold`` of the historical
    observations for that slot saw a ticket.

    Returns a frame of dow, tod, open_rate, is_open.
    """
    df = add_time_keys(buckets)
    agg = (
        df.assign(had_order=(df["ticket_count"] > 0).astype(float))
        .groupby(["dow", "tod"], as_index=False)
        .agg(open_rate=("had_order", "mean"), n_obs=("had_order", "size"))
    )
    agg["is_open"] = agg["open_rate"] >= threshold
    return agg
