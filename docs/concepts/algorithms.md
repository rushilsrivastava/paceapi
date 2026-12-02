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

Because all three algorithms use constant memory per key (no per-request timestamp log), none bounds every arbitrary interval to `limit`. Worst case for a caller who spends a full allowance at the very end of a window and then retries continuously:

| Algorithm | Within moments of the boundary | Across one full period |
|---|---|---|
| `FixedWindow` | 2x `limit` (two back-to-back bursts) | 2x `limit` |
| `SlidingWindow` | `limit` (no second burst) | just under 2x `limit` |
| `TokenBucket` | `limit` (the initial burst) | just under 2x `limit` (burst plus refill) |

Under evenly distributed traffic, `SlidingWindow` tracks the nominal limit closely.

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
- **Clock regressions:** A backward clock jump of up to one period never resets or refills a bucket early. State more than one period ahead of the clock is discarded, so a larger jump cannot lock callers out.
