# KitchenPilot — Phase 1: ingestion, bucketing, item mix

Clean historical order data from Square, flowing into a 15-minute demand grid,
plus a profile of **what comes out of the kitchen during a rush of a given
shape**.

**Phase 1 is data only.** No model, no webhook listener, no API layer. Those come
after the data here is verified. See [Not in Phase 1](#not-in-phase-1).

> This is the second iteration. v1 lived in this repo's git history and in
> `archive/v1/`. What survived the rewrite is listed in
> [Carried over from v1](#carried-over-from-v1).

---

## Quickstart

```bash
uv venv --python 3.12
uv pip install -e ".[dev,extras]"
cp .env.example .env
cp data/menu.example.json data/menu.json    # then put the real menu in it
```

No `uv`? On CachyOS/Arch: `paru -S uv`. Or `curl -LsSf https://astral.sh/uv/install.sh | sh`.
Without `uv` at all, `python3.12 -m venv .venv && .venv/bin/pip install -e ".[dev,extras]"` works.

Synthetic history — no Square account needed:

```bash
export KP_LOCATION_ID=LSIM0001
uv run kp seed --years 2       # 2 years of Square-shaped orders with line items
uv run kp pipeline             # bucket -> items -> mix
uv run kp stats
uv run kp rush --dow 4 --daypart dinner --band high --orders 40
```

Real history from Square: see [SQUARE_ACCESS.md](SQUARE_ACCESS.md).

```bash
uv run kp doctor               # what's configured, what's missing, what to run next
uv run kp backfill
uv run kp pipeline
uv run kp stats
```

---

## Commands

| | |
|---|---|
| `kp doctor` | What's configured, what's missing, and the next step to run |
| `kp init` | Create schema, register the location and its service hours |
| `kp seed` | Generate synthetic history. No credentials needed |
| `kp backfill` | Pull real history from the Square Orders API |
| `kp bucket` | `raw_orders` → `volume_buckets` (15-minute grid) |
| `kp items` | Parse stored order payloads → `raw_order_items`. **Makes no Square calls** |
| `kp mix` | `raw_order_items` → `item_buckets` → `item_mix_profile` |
| `kp pipeline` | `bucket` → `items` → `mix`, in order |
| `kp stats` | Row counts, date range, orders/day min/max/mean |
| `kp rush` | What gets ordered during a rush of this shape |

---

## What gets ordered during a rush

```
$ kp rush --dow 4 --daypart dinner --band high --orders 40

Fri dinner, high volume  (7-31 orders per 15 min, n=557 buckets)

  item                 cat        share  per order   attach
  -------------------- -------- ------- ---------- --------
  Fries                side      16.5%       0.52   46.7%
  Fountain Soda        drink     10.4%       0.32   30.2%
  Classic Smash        burger    10.2%       0.32   29.8%
  ...

  Prep list for 40 orders in this window:
      21  x  Fries
      13  x  Fountain Soda
      13  x  Classic Smash
```

### Why it is conditioned on volume, not just time

Mix shifts under pressure. When the line is slammed, share moves toward the fast,
simple items and away from the fussy ones. On the synthetic fixture, comparing
quiet Friday dinners to slammed ones:

| item | quiet | slammed | shift |
|---|---:|---:|---:|
| Classic Smash | 7.4% | 10.2% | **+38%** |
| Fries | 13.4% | 16.5% | **+23%** |
| BBQ Brisket | 3.9% | 2.6% | **−35%** |
| Side Salad | 1.9% | 1.3% | **−34%** |

A profile keyed only on day and daypart averages that away and tells you the
same thing about a dead Tuesday and a 31-order Friday peak. So the conditioning
key is `(day_of_week, daypart, volume_band)`.

`volume_band` is a tercile of order count **within** that day and daypart, taken
over open buckets that actually sold something — via `CUME_DIST`, not `NTILE`.
Order counts are small integers with heavy ties, and `NTILE` splits a tie across
bands to keep group sizes equal, which produced overlapping bands (a 1-order
bucket landing in `high`) and made the thresholds useless. `CUME_DIST` gives
tied values the same rank, so bands are contiguous ranges — uneven in size,
which is the honest result for discrete counts.

`volume_band_thresholds` maps a **predicted** order count back onto a band, so
the profile works forward and not only in hindsight:

```
low    1-2  orders/15min   n=376
mid    3-6                 n=572
high   7-31                n=557
```

> **`volume_band` is descriptive, never a model input.** It is derived from the
> bucket's own `order_count`. Feeding it to a forecaster leaks the label.

---

## Schema

Every table is keyed by `(tenant_id, location_id, …)` even though one tenant
exists today. Retrofitting those columns later means migrating a multi-year
table *and* rewriting every query.

### `raw_orders`

One row per Square order. PK `(tenant_id, location_id, order_id)`.

| column | notes |
|---|---|
| `created_at` | UTC, as Square reports it |
| `created_at_local` | location wall clock — **the bucketing key** |
| `closed_at` | nullable; kept for later ticket-time features |
| `state` | `COMPLETED` / `OPEN` / `CANCELED` / `DRAFT` |
| `source_channel` | `pos` / `kiosk` / `online` / … normalized from `Order.source.name` |
| `total_amount_cents` | minor units, `BIGINT`. Never a float |
| `version` | resolves upsert conflicts; a stale replay never reverts a row |
| `raw_payload` | full order JSON, unparsed |

Three of these earn their space:

- **`state`** — Square returns canceled orders. Counting them inflates volume
  and trains the model on orders that never hit the line.
- **`created_at_local`** — day-of-week and hour-of-day are local concepts for a
  restaurant. Bucketing in UTC shifts every feature by 6–7 hours.
- **`raw_payload`** — this is what made item ingestion free. `kp items` derived
  267k line items from two years of stored payloads with **zero** Square calls.
  Had v1's decision to skip item ingestion also skipped the payload, that would
  have been a second two-year backfill.

### `volume_buckets`

15-minute demand grid. PK `(tenant_id, location_id, bucket_start)`.

- Buckets are **half-open** `[start, start + 15m)` in local time.
- The spine is **dense**: every slot exists, including zeros. A model that never
  sees a lull cannot predict one.
- Closed hours are flagged with `is_open`, not deleted — the grid stays regular
  so the window functions stay exact.

Rolling columns, all strictly backward-looking with the **current bucket
excluded** (including it leaks the label):

| column | definition |
|---|---|
| `roll7_same_slot_avg` | same slot-of-day, previous 7 days |
| `roll30_same_slot_avg` | same slot-of-day, previous 30 days |
| `roll4_same_slot_dow_avg` | same slot **and weekday**, previous 4 weeks |
| `roll30_daily_total_avg` | daily order total, previous 30 days (level/trend) |

### Item tables

| table | shape |
|---|---|
| `menu_items` | dimension; `item_key` is the Square `catalog_object_id` when present, else a slug of name\|variation |
| `raw_order_items` | one row per order line; `created_at_local` and `state` denormalized so mix bucketing needs no join |
| `item_buckets` | **sparse** (bucket, item) pairs that actually sold |
| `item_mix_profile` | shares, attach rates and units-per-order by `(dow, daypart, volume_band)` |
| `volume_band_thresholds` | maps a predicted order count onto a band |

`item_buckets` is sparse on purpose: dense would be ~70k buckets × ~20 items =
1.4M rows, ~90% zeros. The volume model needs a dense grid; a mix model needs
observed shares.

### Supporting tables

`locations` · `business_hours` · `calendar_days` · `backfill_runs`

---

## The calendar

Four merged sources:

1. **USU academic phase** — `in_session` / `finals` / `break` / `summer` /
   `closed_term`, plus `days_since_term_start` and `is_term_first_week`. This is
   the strongest exogenous regressor available here, and it is why the seeder's
   seasonality is term-driven rather than month-driven. On the fixture it swings
   mean daily orders from **165 in session to 91 in summer**, and welcome week
   runs **+24%** over baseline. Month-of-year would make a model learn "January
   is slow" when the fact is "the dorms are empty until the 5th."
2. **Public holidays** — the `holidays` package when installed (US + state, so
   Pioneer Day appears); otherwise a built-in federal + Utah calculator, so
   `is_holiday` is never silently all-false.
3. **Restaurant observances** — Valentine's, Mother's Day, Father's Day,
   Halloween, Christmas Eve, New Year's Eve. Not public holidays, and no holiday
   package flags them, but Mother's Day outranks most federal holidays on covers.
4. **Local events** — not hardcoded. Copy `data/local_events.example.json` to
   `data/local_events.json` and fill in real dates. A USU home game or move-in
   weekend moves downtown Logan more than Columbus Day ever will.

Term dates in `transform/usu_calendar.py` were verified against the USU catalog
on 2026-09-11 for 2025-26, 2026-27 and Spring 2025. **Fall 2024 is unverified** —
that catalog page is no longer public. Re-check it if a backfill reaches back
that far and the term boundary matters.

---

## Square rate limiting

Square publishes **no QPS figure and no leaky-bucket headers**. Their documented
model is reactive: `429 RATE_LIMITED`, back off with exponential backoff plus
jitter. Proactive throttling can therefore only ever be a guess:

1. **Sequential paging, no concurrency.** One location over two years is roughly
   150 pages — a couple of minutes. Parallelism buys nothing and is the fastest
   way to eat a 429.
2. **Conservative client-side token bucket**, default 8 req/s, `SQUARE_MAX_RPS`.
   Insurance, not a documented quota.
3. **Exponential backoff with full jitter** on 429 and 5xx: base 1s, cap 60s,
   6 attempts. `Retry-After` honored if present, though Square doesn't document
   sending one.
4. **Monthly windows with checkpointing** in `backfill_runs`, so a crash or
   exhausted retry budget resumes at the last completed window instead of
   restarting from two years ago. Also keeps SearchOrders cursors short-lived.
5. A failed window is recorded and the run **continues** — one bad month does not
   abandon the backfill. Re-run to retry only the failures.

Idempotency comes from the upsert, not from Square: re-running any window, or the
whole range, converges to the same rows.

Constraints honored: `limit` max 1000 (default 500), max 10 `location_ids` per
request, `sort_field` must match the `date_time_filter` field.

---

## Storage backends

`storage/base.py` defines `OrderStore`. Nothing in ingestion or transform knows
which engine is behind it.

- **`duckdb`** — the default and intended production backend.
- **`sqlite`** — stdlib, no wheels. It proves `OrderStore` is a real seam (a
  second backend dropping in is the same property that makes the eventual
  Postgres swap a swap and not a rewrite), and keeps the pipeline runnable where
  DuckDB can't be installed. Not tuned for two years of analytical scans.

Pick one with `--backend`, or let it infer from the `KP_DB_PATH` suffix. Each
backend owns its dialect file; Postgres is a third sibling.

---

## Tests

```bash
uv run pytest
```

Every test loops over all available backends, so with DuckDB installed the same
assertions cover both engines. 28 tests:

- **Idempotency** — backfill twice, row count unchanged; duplicates within one
  batch collapse; higher `version` wins and a stale replay does not revert;
  completed windows skipped on resume; a failed window is recorded while the
  others still load; paging reaches every order.
- **Bucket boundaries** — exact edges and one millisecond before them; half-open
  never double-counts; midnight splits days; **local time, not UTC**; dense
  spine including zeros; canceled excluded by default; rolling columns exclude
  the current bucket; `is_open` tracks service hours; calendar flags land.
- **Item mix** — `item_key` stable across renames; items parse from stored
  payloads; re-parse is idempotent; unknown items kept as `other` not dropped;
  `item_buckets` sparse and reconciling; canceled items excluded; shares sum to
  1.0 per context; `qty_per_order` converts to a prep quantity; **mix shifts
  between volume bands**; band ranges contiguous, never overlapping.

If no package index is reachable, `python tools/run_tests.py` runs the same tests
with the stdlib only. `pytest` is the supported path.

---

## Carried over from v1

| from v1 | where it went |
|---|---|
| `calendar_usu.py` | `transform/usu_calendar.py` — stdlib rewrite, dates re-verified, wired into `calendar_days` and `volume_buckets` |
| `core/metrics.py` | `metrics.py` — stdlib rewrite. WAPE as the headline %, guarded MAPE, bias tracked separately. Unused in Phase 1; Phase 2 starts with it |
| `core/intraday.py` | [`docs/findings-intraday.md`](docs/findings-intraday.md) — the code needed v1's model layer, but the measured negative result is worth more than the feature |
| `SQUARE_ACCESS.md` | kept, commands updated |
| gamma-Poisson arrivals | `seed.py` — overdispersed bucket counts, so a model can't cheat on unrealistically tidy variance |
| Postgres leakage guard | noted in SQUARE_ACCESS.md for Phase 3: `CHECK (predicted_at < bucket_start)` plus append-only triggers |

Not carried: the FastAPI app, webhook receiver, `core/models.py` and `backtest.py`
(Phase 2/3, and this iteration's schema differs), 30-minute buckets, pandas/numpy.

---

## Known limitations

- **DST.** A dense local-time spine has 96 slots every day, so spring-forward
  leaves an empty hour and fall-back folds two real hours into one. Both land at
  ~2am when the restaurant is closed. Wall-clock is the right grid for staffing;
  a deliberate trade, not an oversight.
- **Item categories come from `data/menu.json`**, because Square's Orders API
  does not return them — they live in the Catalog API. A catalog sync is the
  proper fix. Unrecognized items ingest as `other`, never dropped.
- **`menu_items.item_name` uses `MAX()`** across rows sharing an `item_key`.
  Identical for one-name-per-key; a renamed item picks the alphabetically-last
  name until that catalog sync exists.
- **Sandbox has no history.** See SQUARE_ACCESS.md.
- **Full rebuild.** `kp bucket` / `kp mix` rebuild the whole location. At this
  size it takes seconds. It becomes incremental when it stops being fast.
- **Location timezone comes from `KP_LOCATION_TZ`**, not from Square's Location
  object. Fine for one location; `GET /v2/locations` should populate it once
  there are several.
- **`pytz` is pinned as a hard dependency** because DuckDB's Python client needs
  it for `TIMESTAMPTZ` conversion and does not declare it itself. Without it,
  every DuckDB query touching `created_at` fails with
  `Required module 'pytz' failed to import`. The SQLite backend doesn't need it.

---

## Not in Phase 1

Model, feature engineering, webhook listener, FastAPI layer, multi-location
rollups, Postgres backend, Catalog API sync. Next session starts from the
verified data here.
