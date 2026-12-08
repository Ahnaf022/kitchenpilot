# Finding: intraday re-forecasting did not work on fixture data

Carried forward from KitchenPilot v1. The code was removed in the rewrite; the
measurement is the part worth keeping, because it will save re-deriving the same
dead end in Phase 2.

## The idea

Seasonal models forecast a *typical* Friday. They cannot know that this
particular Friday is running hot — weather, a home game letting out, a
competitor closed, or plain randomness. By 2pm the day itself has told you
something: if lunch ran 25% over its own forecast, maybe dinner will too.

That is also the horizon that matters operationally. A forecast made at 4am for
tonight is a scheduling tool. A forecast made at 3pm for 6pm is a "call someone
in / cut someone early" tool.

## The measurement

Re-anchoring the rest of the day on the observed to-date ratio, swept over the
weight given to that ratio:

| weight | per-bucket MAE | skill vs plain blend |
|---:|---:|---:|
| 0.00 | 1.6157 | +0.00% |
| 0.05 | 1.6138 | +0.12%  ← optimum, i.e. noise |
| 0.10 | 1.6173 | −0.10% |
| 0.15 | 1.6258 | −0.62% |
| 0.30 | 1.6721 | −3.48% |
| 0.50 | 1.7338 | −7.31% |

## Why

What the 2pm ratio contains is day-level signal **plus counting noise**. On the
fixture, day-to-day variation was ~10% while sampling noise on a few hours of
ticket counts was ~24% — so roughly 85% of what looks like "today is running
hot" is not. Scaling the evening by it makes the forecast worse, in proportion
to how much you trust it.

Two attempts to derive the weight analytically, both recorded because the
failure is more informative than the feature:

1. **Hand-picked constant (~0.35).** Lost by 1.4% at every origin hour.
2. **Empirical-Bayes shrinkage** — estimate `Cov(r−1, R−1) / Var(r−1)` from
   history, the textbook optimal shrinkage of an observed ratio onto the
   quantity it predicts. It returned ~0.5. Variance arithmetic on the generator
   says the true value is ~0.15; the direct sweep says ~0.05. The estimator was
   off by 3–10x, in the dangerous direction. De-trending changed nothing. It was
   removed rather than shipped: a confident wrong number is worse than no number.

## What this does and does not tell you

**This conclusion is about the fixture, not about the restaurant.** The
generator's day-level variance is a number invented for testing. A real
restaurant in a college town — USU football Saturdays, storms, event nights,
finals week — plausibly has far more day-level variance and far more to gain.

## Carry into Phase 2

- Wire the feature in with the weight defaulting to **0.0**, which is exactly
  the seasonal blend, so it is safe to leave present but inert.
- Find the weight by **direct sweep on real history**, not by an estimator.
  Slower, and immune to being confidently wrong.
- A winner at weight 0.0 on real data means the partial day carries no usable
  signal here and the feature should stay off.
