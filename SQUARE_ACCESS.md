# Square access — what's blocked and how to unblock it

The Square account belongs to the owner/GM, so this is the one step that can't be
self-served. Two paths below: what to ask for, and what to do once you have it.

---

## The ask

Keep it small and concrete. You're asking for **read-only API access**, not
admin, and nothing you do touches the POS, the menu, or payouts.

What you actually need:

| Thing | Why | Risk to them |
|---|---|---|
| A **sandbox** app in the Square Developer Console | Build and test against fake data | Zero — sandbox is a separate universe from the real account |
| Later: a production access token with **`ORDERS_READ`** and **`PAYMENTS_READ`** only | Read historical + live order volume | Read-only. Cannot refund, void, change prices, or move money |
| A webhook subscription pointed at your endpoint | Live order events instead of polling | Outbound only. Square pushes; nothing writes back |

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
the model and the accuracy report work identically. Not a dead end.

---

## Setup once you have access

### 1. Sandbox app
1. [developer.squareup.com/apps](https://developer.squareup.com/apps) → **+**
2. Open the app → **Credentials** → toggle to **Sandbox**
3. Copy the **Sandbox Access Token** → `SQUARE_ACCESS_TOKEN` in `.env`
4. **Locations** tab → copy the sandbox location ID → `SQUARE_LOCATION_ID`
5. `SQUARE_ENV=sandbox`

Verify: `python -m kitchenpilot.cli doctor`

### 2. Seed sandbox data
Sandbox starts empty, so the backfill has nothing to find. Either use Square's
sandbox seed data, or generate orders via the Orders API. Either way the point is
exercising pagination and chunking, not realism — realism comes from
`--synthetic` and, eventually, production.

### 3. Webhooks
1. Expose the receiver: `uvicorn app.main:app --port 8000` behind a tunnel
   (`cloudflared tunnel --url http://localhost:8000` or ngrok)
2. Developer Console → **Webhooks** → **Subscriptions** → **Add**
3. Notification URL: `https://<your-tunnel>/webhooks/square`
4. Events: `order.created`, `order.updated`, `payment.updated`
5. Copy the **Signature key** → `SQUARE_WEBHOOK_SIGNATURE_KEY`
6. Put the notification URL in `SQUARE_NOTIFICATION_URL` **exactly as registered**

> The single most common failure here is a URL mismatch. The signature is computed
> over `notification_url + raw_body`, so a trailing slash, an added port, or an
> http/https difference makes every event fail verification with no other symptom.
> Tunnel URLs change on restart — update both the subscription and `.env` together.

Test with the **Send Test Event** button in the console before wiring anything else.

### 4. Supabase
Project Settings → Database → connection string → `DATABASE_URL`, then:

```bash
psql "$DATABASE_URL" -f sql/001_schema.sql
```

Use the direct connection (5432) for the schema DDL, the pooled one (6543) for
the running service.

### 5. Production, when the sandbox path works end to end
- Generate a production token scoped to **`ORDERS_READ` + `PAYMENTS_READ` only**
- `SQUARE_ENV=production`
- `python -m kitchenpilot.cli backfill --max-years 2` — it discovers the real
  earliest order date first and shrinks the range to fit rather than hammering
  the API for months that don't exist
- Then `python -m kitchenpilot.cli backtest` for the first real accuracy number

Keep the production token out of git. `.env` is already gitignored.
