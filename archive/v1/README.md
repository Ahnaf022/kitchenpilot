# KitchenPilot v1 — Rush Prediction Engine

Predicts ticket volume per 30-minute window for a single restaurant from Square
order data, and — the part that actually matters — **scores itself continuously**
so the error rate is always visible and trending.

No dashboard, no LLM layer, no staffing suggestions. Those come after the engine
is proven accurate.

---

## Status

| Deliverable | State |
|---|---|
| Normalizer + gap-free time series | done, tested |
| Baseline model + benchmark | done, beats benchmark by ~25% on fixture data |
| Accuracy tracking (MAE / WAPE / bias, by horizon) | done, CLI report |
| Rolling-origin backtest | done — gives a real accuracy number **today** |
| Postgres/Supabase schema | done, with leakage guard enforced in-DB |
| Square client + chunked backfill | done, **untested against a live account** |
| Webhook receiver | done, **untested against a live account** |

Everything except the two Square-facing pieces runs and is tested right now
against a synthetic fixture. Those two need credentials — see
[`SQUARE_ACCESS.md`](SQUARE_ACCESS.md).

---

## Quick start

```bash
./setup.sh                    # creates .venv and installs deps
source .venv/bin/activate

# Prove the engine works with no Square account and no database:
python -m kitchenpilot.cli backtest --synthetic

# Check what config is still missing:
python -m kitchenpilot.cli doctor

pytest -q
```

Once credentials exist:

```bash
cp .env.example .env          # fill it in
psql "$DATABASE_URL" -f sql/001_schema.sql
python -m kitchenpilot.cli backfill --max-years 2
python -m kitchenpilot.cli backtest        # now on real history
python -m kitchenpilot.cli predict
uvicorn app.main:app --reload --port 8000  # webhook receiver
python -m kitchenpilot.cli accuracy        # live accuracy trend
```

---

## Six design calls I made, and why

These are the places the kickoff spec and this implementation differ. Push back
on any of them.

### 1. MAPE is kept but guarded; WAPE is the headline percentage

The spec asked for MAE/MAPE. MAE stays as the headline absolute number. MAPE is
computed but only over buckets with ≥5 actual tickets, and the report says what
fraction of data that covers.

Reason: this series is mostly near-zero by construction. A 2:30pm Tuesday with 1
real ticket and a forecast of 2 scores 100% error, and twenty of those drown out
a perfectly forecast Friday dinner. MAPE is also asymmetric — a model can lower
it just by forecasting low, which is the exact wrong bias for staffing. And it's
undefined at zero, which this series is full of.

**WAPE** (`sum|error| / sum|actual|`) aggregates before dividing, so the dinner
rush drives the number the way it drives the kitchen. That's the percentage to
quote to a GM. On the fixture: WAPE 51.6% vs a raw MAPE that would read far worse
while describing the same forecast.

**Bias** (mean signed error) is tracked separately and matters as much as
magnitude. Off by 3 in both directions is noise; under by 3 every Friday is a
staffing failure with a cause.

### 2. Nothing ships without beating seasonal-naive

`SeasonalNaive` — "same weekday, same slot, last week" — is implemented, logged
in production alongside the real model, and is the bar. Most restaurant demand
forecasts never beat this; they just never measured against it. `backtest`
prints a verdict, and it says `do NOT ship` when the lookup table wins.

Current fixture result: **+24.5% MAE skill**. That's the number to beat with
anything heavier later.

### 3. You don't have to wait for webhooks to know the error rate

The spec framed accuracy as accumulating after go-live. Backfill already
contains the answer. `core/backtest.py` replays history with strict
rolling-origin discipline — at each origin the model refits on *only* prior data
— and produces the same metrics the live loop will. Day one, not week six.

The live log then confirms the backtest instead of being the first evidence of
anything.

### 4. Month-of-year is shrunk hard, and USU calendar does the real work

With ~1 year of history there is exactly **one** observation of "November".
Taking its ratio at face value is fitting noise and calling it seasonality.

Every multiplier is pulled toward 1.0 by `n / (n + k)`. On the fixture, month
multipliers all land in 0.98–1.06 — the model correctly declined to invent
seasonality it can't yet see. As years accumulate the same code trusts them
more, no changes needed.

What it *can* see is the **Utah State academic calendar**. For a downtown Logan
restaurant, ~28k students arriving and leaving is the dominant exogenous driver,
and it's a known-in-advance step function rather than something to infer from two
noisy years. On the fixture the model recovered it cleanly:

```
in_session 1.44   finals 1.06   break 0.96   closed_term 0.93   summer 0.84
```

USU phase is fit *before* month-of-year (they're collinear in Logan — "January"
and "spring semester starts" are nearly the same event), and month is then fit
on the residual so the effect isn't double-counted.

Dates live in `calendar_usu.py` as a plain table. **The 2024–25 entries are
approximate** — verify them if backfill reaches that far.

### 5. Bucket on `created_at`, never `closed_at`

Rush is kitchen load: it starts when the ticket fires, not when the guest
settles. A table open 40 minutes would land its demand in the wrong window.
`closed_at` also lags in ways documented in Square's own developer forums.
`payment.updated` is still ingested — it confirms an order, it doesn't place it
in time.

### 6. Service hours are learned, not hardcoded

A `(weekday, slot)` counts as open when ≥25% of historical observations saw a
ticket. Hours change — summer hours, a killed slow Monday — and hardcoded ones
mean the accuracy report quietly rots. Closed buckets forecast exactly 0 and are
excluded from scoring, because scoring a forecast into a closed window flatters
the metrics.

Related: the bucket grid is **zero-filled**. If you only store buckets that had
orders, the model never learns the dead hours *and* every over-prediction into an
empty window silently disappears from the error rate.

---

## Integrity guarantees

The accuracy log is worthless if it can be massaged, so three things are enforced
rather than trusted:

1. **`CHECK (predicted_at < bucket_start)`** in Postgres. A prediction not made
   strictly before its window is a lookup, not a forecast. Enforced in the DB so
   no future code path can bypass it. (This constraint caught a real off-by-one
   in the backtest during development — see `test_backtest_never_leaks`.)
2. **`predictions` is append-only** — a trigger rejects UPDATE and DELETE.
   Re-scoring writes to a separate `prediction_scores` table.
3. **Horizon is recorded per row.** A forecast made 30 minutes out and one made 7
   days out are different products with different error rates; averaging them
   hides both.

## Webhook correctness

Square does not guarantee ordering or exactly-once delivery, and retries for up
to 24 hours. Handled explicitly:

- **Signature** verified over the **raw** body before any parsing
  (`HMAC-SHA256(key, notification_url + body)`, base64, constant-time compare).
  Parse-then-reserialize breaks it every time. `SQUARE_NOTIFICATION_URL` is
  configured, not reconstructed — a proxy adding a port or a trailing slash
  produces valid-looking requests that never verify.
- **Dedupe** on Square's `event_id` at the raw-landing primary key.
- **Out-of-order guard**: order upserts apply only `where version <= excluded.version`,
  so a late stale `order.updated` can't clobber a newer one.
- **Fast ack**: raw event lands, 200 returns, processing happens in a background
  task. Square counts ~10s as a timeout.
- **Reconcile job** re-pulls a recent window from the Orders API, because a
  dropped notification should cost minutes of accuracy, not forever.

---

## Layout

```
kitchenpilot/
  config.py            env-driven settings
  calendar_usu.py      USU academic calendar + Utah holidays
  synthetic.py         test fixture — realistic, NOT a simulator
  core/                pure pandas, no DB, no network — all unit-tested
    buckets.py         orders -> gap-free 30-min series; learned open hours
    models.py          SeasonalNaive (benchmark) + SeasonalBlend (candidate)
    metrics.py         MAE / WAPE / sMAPE / guarded MAPE / bias
    backtest.py        rolling-origin replay + head-to-head
  adapters/            everything that touches the outside world
    square_client.py   Connect v2: locations, SearchOrders, earliest-order probe
    normalize.py       Square JSON -> flat rows
    webhooks.py        signature verification
    db.py              Postgres repository
  jobs/                backfill / predict / process_events
app/main.py            FastAPI receiver + /predictions
sql/001_schema.sql     schema, constraints, accuracy views
```

`core/` deliberately knows nothing about Square or Postgres. That's why the whole
model can be tested with no credentials and no database.

---

## Known gaps

- **No `0–4h` horizon band yet.** Backtest origins are daily at 4am, so the
  shortest horizon to a service bucket is ~7h. Intraday re-forecasting (predict
  at 11am for the 6pm rush, using the morning's actuals) is the obvious next win
  and is where a rush-prediction tool earns its keep operationally.
- **Ticket count is a proxy for kitchen load.** A 6-top and a single coffee are
  one ticket each. `item_qty` is already collected; a weighted load target is a
  cheap upgrade once someone can say what the real constraint is (grill? fry?
  expo?).
- **Square pieces are unexercised.** Written to spec against current docs, but
  no live call has been made.

## Next, in order

1. Get sandbox credentials, run `backfill` against sandbox, confirm the client
   paginates and chunks correctly.
2. Point at production read-only, backfill real history, re-run `backtest`. The
   real accuracy number replaces the fixture number.
3. Stand the webhook receiver up behind a tunnel, confirm signature verification
   against real Square traffic, watch `accuracy` for two weeks.
4. **Only then** evaluate gradient-boosted trees or Prophet — as a documented
   delta against the logged baseline, not a default.

## Sources

- [Square Orders API — SearchOrders](https://developer.squareup.com/reference/square/orders-api/search-orders)
- [SearchOrdersDateTimeFilter — filter field must match sort field](https://developer.squareup.com/reference/square/objects/SearchOrdersDateTimeFilter)
- [Square Webhooks — overview, retries, `event_id` idempotency, no ordering guarantee](https://developer.squareup.com/docs/webhooks/overview)
- [Verify and Validate an Event Notification](https://developer.squareup.com/docs/webhooks/step3validate)
- [USU 2025–2026 academic calendar](https://catalog.usu.edu/pages/Kd7pupqwliIF8RdAbYhx)
- [USU 2026–2027 academic calendar](https://catalog.usu.edu/pages/BE3eydcZFJn50bDP0zEQ)
