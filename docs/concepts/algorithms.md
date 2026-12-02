# Rate limiting algorithms

`paceapi` ships three O(1)-memory rate limiting algorithms. Each interprets a rate such as `100/minute` differently with respect to bursts and window boundaries.

## Comparison

| Algorithm | State per key | Behavior |
|---|---|---|
| [`SlidingWindow`][paceapi.ratelimit.algorithms.SlidingWindow] (default) | 3 numbers | Approximates a rolling window ending now |
| [`FixedWindow`][paceapi.ratelimit.algorithms.FixedWindow] | 2 numbers | Exact count per clock-aligned window |
| [`TokenBucket`][paceapi.ratelimit.algorithms.TokenBucket] | 2 numbers | Allows bursts up to `limit`, then refills smoothly |

- **Fixed window:** Divides time into clock-aligned intervals of length `period`. Simple and resets at predictable boundaries.
- **Sliding window (counter approximation):** Tracks the current and previous fixed windows, weighting the previous window by its overlap with the rolling period ending now (e.g., 10s into a minute, the prior minute contributes 5/6 of its count).
- **Token bucket:** Starts full with `limit` tokens and refills continuously at `limit / period` tokens/second.

## Burst and boundary characteristics

Because all three algorithms use constant memory per key (no per-request timestamp log), each permits up to 2x the nominal limit across short boundary windows in the worst case:

- **Fixed window:** Full burst at the end of one window followed immediately by another at the start of the next.
- **Sliding window:** Same worst case only if all prior-window traffic landed at its very end; under evenly distributed traffic it tracks the nominal limit closely.
- **Token bucket:** Full initial burst of `limit` plus tokens refilled over the following period.

Guarantees:

- `FixedWindow` and `SlidingWindow` never exceed `limit` within any single clock-aligned window.
- `TokenBucket` never exceeds `limit + refill` over any interval.

## Choosing an algorithm

- **`SlidingWindow` (default):** Best general-purpose choice for API rate limits ("100 requests per minute") with smoother boundary behavior than fixed windows.
- **`FixedWindow`:** Best when quotas should reset on predictable wall-clock intervals.
- **`TokenBucket`:** Best for traffic smoothing with controlled bursts, and required for post-execution debt repayment (e.g., [LLM token budgets](../recipes/token-budget.md)).

## Shared semantics

- **Zero cost (`cost=0`):** Reads remaining balance without consuming quota.
- **Oversized cost (`cost > limit`):** Always denied; `retry_after` equals one full period.
- **Forced cost (`force=True`):** Recorded even when exceeding remaining quota (used by `Meter.charge()` and failure limits). In `TokenBucket`, this creates negative balance (debt) repaid by refill before future requests succeed.
- **Clock regressions:** Backward clock jumps never trigger early resets or refills.
