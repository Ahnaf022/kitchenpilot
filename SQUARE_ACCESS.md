# Square access — what's blocked and how to unblock it

Carried forward from KitchenPilot v1, with the commands updated for the current
CLI. The Square account belongs to the owner/GM, so this is the one step that
can't be self-served.

---

## The ask

Keep it small and concrete. You're asking for **read-only API access**, not
admin, and nothing you do touches the POS, the menu, or payouts.

| Thing | Why | Risk to them |
|---|---|---|
| A **sandbox** app in the Square Developer Console | Build and test against fake data | Zero — sandbox is a separate universe from the real account |
| Later: a production access token with **`ORDERS_READ`** and **`PAYMENTS_READ`** only | Read historical + live order volume | Read-only. Cannot refund, void, change prices, or move money |
| A webhook subscription pointed at your endpoint (Phase 3) | Live order events instead of polling | Outbound only. Square pushes; nothing writes back |

Suggested wording — adjust to how you actually talk to them:

> I'm building a tool for my Information Systems degree that predicts our rush
> windows from our own order history — so we can see a Friday spike coming
> instead of reacting to it. It needs read-only access to the Square order data.
> I'd start in Square's sandbox, which is fake data and touches nothing real.
> If it turns out to be accurate, I'd want a read-only token for the real
> account — that permission can't refund, void, or change anything, and you can
> revoke it any time from the Developer Console.
> Can I get set up as a developer on the account, or would you rather create the
> app and hand me the token?

Two things worth being straight about up front, because they'll come up anyway:

- **It's the restaurant's data, not yours.** Ask before it's on your laptop, not
  after. That's also the difference between "he built us a thing" and "he was
  pulling our sales data."
- **Say what you want out of it.** A portfolio piece for AI/data-engineering
  applications is a perfectly good reason and doesn't undercut the pitch — it
  makes it credible that you'll actually finish it.

If they'd rather not grant anything: a CSV export of order history from the
Square dashboard still feeds the whole backfill path. Slower, no live loop, but
the bucketing and the mix profile work identically. Not a dead end.

---

## Setup once you have access

### 1. Sandbox app

1. [developer.squareup.com/apps](https://developer.squareup.com/apps) → **+**
2. Open the app → **Credentials** → toggle to **Sandbox**
3. Copy the **Sandbox Access Token** (starts `EAAA`) → `SQUARE_ACCESS_TOKEN` in `.env`
4. **Locations** tab → copy the sandbox location ID → `KP_LOCATION_ID`
5. `SQUARE_ENV=sandbox`

Verify:

```bash
uv run kp doctor
```

### 2. Sandbox starts empty

There is no history in a fresh sandbox, so the backfill finds nothing. Sandbox
proves the **auth, paging, rate-limit and upsert path** works; it cannot
validate the demand model or the item mix.

Either create a handful of orders via `POST /v2/orders` and pay them with a
[sandbox test card](https://developer.squareup.com/docs/devtools/sandbox/payments),
or skip it and use `kp seed` — which generates two years of Square-shaped orders
with line items and runs them through the identical ingest path.

### 3. The menu

Square's Orders API returns line item *names* but not categories — those live in
the Catalog API, which this phase does not call yet. Until it does,
`data/menu.json` is the name → category mapping.

```bash
cp data/menu.example.json data/menu.json
# then replace the generic burger menu with the real one
```

This is a 5-minute job and it is what makes the item mix real. Every item not in
the file still ingests, tagged `other`.

### 4. Production, when the sandbox path works end to end

- Generate a production token scoped to **`ORDERS_READ` + `PAYMENTS_READ` only**
- `SQUARE_ENV=production`
- Then:

```bash
uv run kp doctor
uv run kp backfill --start 2024-09-01
uv run kp pipeline
uv run kp stats
uv run kp rush --dow 4 --daypart dinner --band high --orders 40
```

Keep the production token out of git. `.env` is already gitignored.

### 5. Webhooks and Postgres — Phase 3, not now

Both worked in v1 and neither is wired up in this iteration yet. When they come
back, two things from v1 are worth carrying over verbatim:

- **The signature gotcha.** Square computes the signature over
  `notification_url + raw_body`. A trailing slash, an added port, or an
  http/https difference makes every event fail verification with no other
  symptom. Tunnel URLs change on restart — update the subscription and `.env`
  together.
- **The leakage guard.** v1's Postgres schema enforced
  `CHECK (predicted_at < bucket_start)` on the prediction log, with UPDATE and
  DELETE blocked by trigger. A prediction whose `predicted_at` is not strictly
  before the window it forecasts is a lookup, not a prediction, and it makes
  every accuracy number a lie. Enforce it in the database so no future code path
  can bypass it.
