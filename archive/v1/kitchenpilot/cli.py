"""KitchenPilot CLI.

    python -m kitchenpilot.cli doctor
    python -m kitchenpilot.cli backtest --synthetic
    python -m kitchenpilot.cli backfill --max-years 2
    python -m kitchenpilot.cli predict --horizon-days 7
    python -m kitchenpilot.cli accuracy --weeks 12
"""
from __future__ import annotations

import argparse
import json
import logging
import sys

import pandas as pd

from .config import SETTINGS

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")


# -- pretty printing --------------------------------------------------------
def _fmt(v, pct=False):
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return "  --  "
    if pct:
        return f"{v * 100:6.1f}%"
    return f"{v:7.2f}"


def _table(rows: list[dict], label_key: str, label_header: str) -> str:
    hdr = f"{label_header:<12} {'n':>7} {'MAE':>8} {'WAPE':>8} {'sMAPE':>8} {'bias':>8} {'mean':>8}"
    lines = [hdr, "-" * len(hdr)]
    for r in rows:
        lines.append(
            f"{str(r[label_key]):<12} {r['n']:>7} {_fmt(r['mae'])} "
            f"{_fmt(r['wape'], True)} {_fmt(r['smape'], True)} "
            f"{_fmt(r['bias'])} {_fmt(r['mean_actual'])}"
        )
    return "\n".join(lines)


# -- commands ---------------------------------------------------------------
def cmd_doctor(args) -> int:
    checks = {
        "SQUARE_ENV": SETTINGS.square_env,
        "SQUARE_ACCESS_TOKEN": "set" if SETTINGS.square_access_token else "MISSING",
        "SQUARE_LOCATION_ID": SETTINGS.square_location_id or "MISSING",
        "SQUARE_WEBHOOK_SIGNATURE_KEY": "set" if SETTINGS.square_webhook_signature_key else "MISSING",
        "SQUARE_NOTIFICATION_URL": SETTINGS.square_notification_url or "MISSING",
        "DATABASE_URL": "set" if SETTINGS.database_url else "MISSING",
        "timezone": SETTINGS.timezone,
        "bucket_minutes": SETTINGS.bucket_minutes,
    }
    for k, v in checks.items():
        flag = "x" if v == "MISSING" else "+"
        print(f" [{flag}] {k:<30} {v}")
    if SETTINGS.square_env == "production":
        print("\n  ! Running against PRODUCTION. Sandbox first.")
    missing = [k for k, v in checks.items() if v == "MISSING"]
    if missing:
        print(f"\n  {len(missing)} setting(s) missing -- see .env.example")
        return 1
    return 0


def cmd_backtest(args) -> int:
    from .core.backtest import compare, report, rolling_origin
    from .core.buckets import to_buckets
    from .core.models import SeasonalBlend, SeasonalNaive

    if args.synthetic:
        from .synthetic import generate_orders
        print("Generating synthetic history (test fixture -- not real data)...")
        buckets = to_buckets(generate_orders(seed=args.seed), tz=SETTINGS.timezone)
    else:
        from .adapters import db
        buckets = db.load_buckets(args.location_id or SETTINGS.square_location_id)
        if buckets.empty:
            print("No buckets in the database. Run backfill first.")
            return 1

    span_days = (buckets["bucket_start"].max() - buckets["bucket_start"].min()).days
    print(
        f"History: {buckets['bucket_start'].min():%Y-%m-%d} -> "
        f"{buckets['bucket_start'].max():%Y-%m-%d} "
        f"({span_days} days, {span_days / 365.25:.2f} years, {len(buckets):,} buckets)\n"
    )

    kw = dict(
        horizon_days=args.horizon_days,
        step_days=args.step_days,
        min_train_days=args.min_train_days,
    )
    naive = rolling_origin(buckets, lambda: SeasonalNaive(), **kw)
    blend = rolling_origin(buckets, lambda: SeasonalBlend(), **kw)
    if blend.empty:
        print("Not enough history to backtest. Need > min-train-days.")
        return 1

    head = compare(blend, naive)
    c, b = head["candidate"], head["benchmark"]

    print("=" * 74)
    print("HEAD TO HEAD  (open service hours only, identical bucket set)")
    print("=" * 74)
    print(_table(
        [{"model": "seasonal_blend", **c}, {"model": "seasonal_naive", **b}],
        "model", "model",
    ))
    print(
        f"\n  MAE skill vs benchmark: {head['mae_skill'] * 100:+.1f}%"
        f"   -> VERDICT: {head['verdict']}"
    )
    print(
        f"  MAPE (guarded, actual >= 5 only): {c['mape_guarded'] * 100:.1f}% "
        f"covering {c['mape_coverage'] * 100:.0f}% of buckets"
        "\n  (unguarded MAPE on this series is meaningless -- see core/metrics.py)"
    )

    rep = report(blend)
    print("\n" + "=" * 74)
    print("SEASONAL_BLEND BY FORECAST HORIZON")
    print("=" * 74)
    print(_table(rep["by_horizon"], "horizon_band", "horizon"))
    print("\n" + "=" * 74)
    print("SEASONAL_BLEND BY WEEKDAY")
    print("=" * 74)
    print(_table(rep["by_dow"], "dow", "weekday"))

    model = SeasonalBlend().fit(buckets)
    print("\n" + "=" * 74)
    print("FITTED MULTIPLIERS (1.0 = no effect; shrunk toward 1.0 by evidence)")
    print("=" * 74)
    print(json.dumps(model.diagnostics, indent=2, default=str))

    if args.out:
        blend.to_csv(args.out, index=False)
        print(f"\nWrote per-bucket backtest rows -> {args.out}")
    return 0


def cmd_tune_intraday(args) -> int:
    """Measure whether same-day data helps forecast the rest of today."""
    from .core.buckets import to_buckets
    from .core.intraday import sweep_weight

    if args.synthetic:
        from .synthetic import generate_orders
        print("Generating synthetic history (test fixture -- not real data)...")
        buckets = to_buckets(generate_orders(seed=args.seed), tz=SETTINGS.timezone)
    else:
        from .adapters import db
        buckets = db.load_buckets(args.location_id or SETTINGS.square_location_id)
        if buckets.empty:
            print("No buckets in the database. Run backfill first.")
            return 1

    print(
        f"Sweeping intraday weights at origins "
        f"{', '.join(f'{h:02d}:00' for h in args.origin_hours)} "
        f"over a {args.horizon_hours}h horizon. This replays history once per "
        f"weight, so it takes a minute.\n"
    )
    df = sweep_weight(
        buckets,
        origin_hours=tuple(args.origin_hours),
        horizon_hours=args.horizon_hours,
        eval_days=args.eval_days,
    )
    if df.empty:
        print("Not enough history to sweep.")
        return 1

    print(f"{'weight':>7} {'n':>7} {'MAE':>9} {'WAPE':>8} {'skill vs blend':>16}")
    print("-" * 52)
    for r in df.sort_values("weight").itertuples(index=False):
        mark = "  <-- best" if r.weight == df.iloc[0]["weight"] else ""
        print(
            f"{r.weight:>7.2f} {r.n:>7} {r.mae:>9.4f} {r.wape * 100:>7.1f}% "
            f"{r.skill_vs_blend * 100:>+15.2f}%{mark}"
        )

    best = df.iloc[0]
    print()
    if best["weight"] == 0.0 or best["skill_vs_blend"] < 0.01:
        print(
            "  VERDICT: leave it off. The partial day carries no usable signal\n"
            "  here -- anything above ~0 makes the forecast worse. This is a\n"
            "  property of THIS data, so re-run it after more history lands."
        )
    else:
        print(
            f"  VERDICT: set weight={best['weight']:.2f} "
            f"({best['skill_vs_blend'] * 100:+.1f}% MAE skill).\n"
            f"  Wire it in via KP_INTRADAY_WEIGHT={best['weight']:.2f}"
        )
    return 0


def cmd_backfill(args) -> int:
    from .jobs.backfill import run
    rows = run(args.location_id, max_years=args.max_years, resume=not args.no_resume)
    print(f"Backfilled {len(rows):,} demand rows.")
    return 0


def cmd_predict(args) -> int:
    from .jobs.predict import run
    df = run(args.location_id, horizon_days=args.horizon_days)
    if df.empty:
        print("No predictions generated.")
        return 1
    blend = df[(df["model_name"] == "seasonal_blend") & (df["is_open"])]
    print(f"{'when':<22} {'tickets':>8} {'range':>14}")
    print("-" * 46)
    for r in blend.head(args.limit).itertuples(index=False):
        print(
            f"{r.bucket_start:%a %Y-%m-%d %H:%M} {r.yhat_tickets:>8.1f} "
            f"{r.yhat_lo:>6.1f} - {r.yhat_hi:<6.1f}"
        )
    print(f"\nLogged {len(df):,} predictions (both models) to the prediction log.")
    return 0


def cmd_accuracy(args) -> int:
    from .adapters import db
    df = db.accuracy_weekly(args.location_id or SETTINGS.square_location_id, args.weeks)
    if df.empty:
        print("No scored predictions yet. Predictions score once their window closes.")
        return 0
    for (model, band), g in df.groupby(["model_name", "horizon_band"]):
        print(f"\n{model}  [{band}]")
        print(f"  {'week':<12} {'n':>6} {'MAE':>8} {'WAPE':>8} {'bias':>8}")
        for r in g.itertuples(index=False):
            print(
                f"  {r.week:%Y-%m-%d} {r.n:>6} {float(r.mae):>8.2f} "
                f"{float(r.wape) * 100:>7.1f}% {float(r.bias):>8.2f}"
            )
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="kitchenpilot")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("doctor", help="check configuration").set_defaults(fn=cmd_doctor)

    b = sub.add_parser("backtest", help="replay history and score the models")
    b.add_argument("--synthetic", action="store_true", help="use the built-in test fixture")
    b.add_argument("--location-id")
    b.add_argument("--horizon-days", type=int, default=7)
    b.add_argument("--step-days", type=int, default=7)
    b.add_argument("--min-train-days", type=int, default=90)
    b.add_argument("--seed", type=int, default=7)
    b.add_argument("--out", help="write per-bucket results to CSV")
    b.set_defaults(fn=cmd_backtest)

    ti = sub.add_parser(
        "tune-intraday", help="measure if same-day data improves the rest-of-day forecast"
    )
    ti.add_argument("--synthetic", action="store_true")
    ti.add_argument("--location-id")
    ti.add_argument("--origin-hours", type=int, nargs="+", default=[11, 14, 17])
    ti.add_argument("--horizon-hours", type=int, default=6)
    ti.add_argument("--eval-days", type=int, default=120)
    ti.add_argument("--seed", type=int, default=7)
    ti.set_defaults(fn=cmd_tune_intraday)

    f = sub.add_parser("backfill", help="pull Square order history")
    f.add_argument("--location-id")
    f.add_argument("--max-years", type=float, default=2.0)
    f.add_argument("--no-resume", action="store_true")
    f.set_defaults(fn=cmd_backfill)

    pr = sub.add_parser("predict", help="generate and log forecasts")
    pr.add_argument("--location-id")
    pr.add_argument("--horizon-days", type=int, default=7)
    pr.add_argument("--limit", type=int, default=30)
    pr.set_defaults(fn=cmd_predict)

    a = sub.add_parser("accuracy", help="weekly accuracy trend from the live log")
    a.add_argument("--location-id")
    a.add_argument("--weeks", type=int, default=12)
    a.set_defaults(fn=cmd_accuracy)

    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
