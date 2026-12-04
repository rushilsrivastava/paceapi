# Migrating from `limits`

Guide for migrating Starlette/FastAPI rate limits from direct [limits](https://github.com/alisaifee/limits) (`v5.x`, sync `limits` or async `limits.aio`) usage to `paceapi`.

If you used `limits` through `slowapi`, start with [From `slowapi`](slowapi.md). If you use `limits` outside Starlette/FastAPI (sync code, Flask/Django, or non-Redis backends such as Memcached or MongoDB), stay on `limits`.

See [Migrating to `paceapi`](index.md#general-differences-across-all-migrations) for shared defaults (no globals, Redis cutover, fail-open behavior).

## API mapping

| `limits` | `paceapi` |
|---|---|
| `MemoryStorage()` / `limits.aio.storage.MemoryStorage()` | `Limiter()` (default [`MemoryStore`][paceapi.stores.memory.MemoryStore]) |
| `storage_from_string("async+redis://...")` / `RedisStorage(...)` | `Limiter(RedisStore(client))` with your own `redis.asyncio` client ([Stores](../learn/rate-limiting/stores.md)) |
| `FixedWindowRateLimiter(storage)` | `Limiter(algorithm=FixedWindow())` (clock-aligned; see below) |
| `SlidingWindowCounterRateLimiter(storage)` | `Limiter()` ([`SlidingWindow`][paceapi.ratelimit.algorithms.SlidingWindow] is the default) |
| `MovingWindowRateLimiter(storage)` | Not built in (see [Not supported](#not-supported)); use `SlidingWindow` or implement [`Algorithm`][paceapi.stores.limiting.Algorithm] |
| `parse("5/minute")` / `RateLimitItemPerMinute(5)` | `"5/minute"` or [`Rate(5, MINUTE)`][paceapi.rates.Rate] |
| `parse_many("2/second;4/minute")` + loop | Pass multiple rates to one call: `limiter.hit(key, "2/second", "4/minute")` or `limiter.limit("2/second", "4/minute")` (atomic all-or-nothing) |
| `await strategy.hit(limit, *identifiers, cost=n)` | `decision = await limiter.hit(key, rate, cost=n, scope=...)` (`decision.allowed` is the boolean) |
| `await strategy.get_window_stats(limit, *identifiers)` | Returned on the same [`Decision`][paceapi.stores.limiting.Decision] (`remaining`, `reset_after`, `retry_after`); no second round trip |
| `await strategy.test(limit, *identifiers, cost=n)` | `decision = await limiter.hit(key, rate, cost=0, scope=...)` and check `decision.remaining >= n` |
| Custom FastAPI `Depends` calling `hit()` + `get_window_stats()` + raising `HTTPException(429)` | `Depends(limiter.limit(...))` (route scoping, headers, and `429` built in) |
| Custom Starlette/ASGI middleware | [`RateLimitMiddleware`](../learn/rate-limiting/starlette.md) |
| `key_prefix=` on storage | `Limiter(..., prefix=...)` |
| `await strategy.clear(limit, *identifiers)` | Not supported (buckets expire by TTL; in tests, create a fresh `Limiter()` or advance [`FrozenClock`](../learn/rate-limiting/testing.md)) |

## Migrated app example

Limiter setup (replacing storage URIs and strategy classes):

```python
--8<-- "examples/from_limits.py:setup"
```

Atomic multi-rate FastAPI route limit (replacing a custom dependency built on `parse_many`, `hit`, and `get_window_stats`):

```python
--8<-- "examples/from_limits.py:route"
```

Direct `limiter.hit()` with variable cost (returning `allowed` and `remaining` in one round trip):

```python
--8<-- "examples/from_limits.py:direct"
```

Peeking remaining quota without consuming it (replacing `test()` + `get_window_stats()`):

```python
--8<-- "examples/from_limits.py:peek"
```

Full example: [`examples/from_limits.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/from_limits.py).

## Behavioral differences

- **Single round trip for check and headers:** `limits`'s `hit()` returns a bare `bool`, so populating headers or reporting remaining quota requires a second `get_window_stats()` call. `paceapi` returns the full [`Decision`][paceapi.stores.limiting.Decision] (`allowed`, `remaining`, `reset_after`, `retry_after`) from the same atomic step.
- **Atomic all-or-nothing multi-rate checks:** Passing several rates to one `limiter.hit()` or `limiter.limit()` evaluates and updates every bucket in a single Redis Lua script (co-located in one Redis Cluster slot via hash tags). If any rate rejects the request, none of the buckets are incremented. Looping over `parse_many(...)` in `limits` evaluates each rule separately.
- **Clock-aligned fixed windows, not first-request:** `limits`'s `FixedWindowRateLimiter` starts a window when a key's first request arrives. `paceapi`'s [`FixedWindow`][paceapi.ratelimit.algorithms.FixedWindow] is clock-aligned to multiples of the period ([Algorithms](../concepts/algorithms.md)). If you need windows that start on each caller's first request, see the [per-caller window custom algorithm example](../extending/algorithm.md).
- **Peeking with `cost=0` vs. `test()`:** `limiter.hit(..., cost=0)` inspects remaining quota without consuming it, and `decision.allowed` is `True` whenever the bucket is not in debt (even when `decision.remaining == 0`). Check `decision.remaining >= cost` rather than `decision.allowed` when porting `test(..., cost=cost)`.
- **Relative durations instead of Unix timestamps:** `Decision.reset_after` and `Decision.retry_after` are relative seconds (`float`), not Unix epoch timestamps like `WindowStats.reset_time`.
- **Caller-owned `redis.asyncio` client and server clock:** [`RedisStore`][paceapi.stores.redis.RedisStore] wraps your own `redis.asyncio` client (`redis>=8.0.0`) rather than creating clients from URIs or defaulting to `coredis`, and uses Redis `TIME` rather than client wall-clock time.
- **Fail-open default with circuit breaker:** Store errors default to `on_store_error="allow"` with `store_timeout` and `store_cooldown` ([Failure modes](../learn/rate-limiting/failure-modes.md)) instead of raising storage errors directly. Pass `on_store_error="raise"` to match `limits`'s default.
- **Rate units:** Supported units are seconds, minutes, hours, and days (express months and years in days).

## Not supported

- `MovingWindowRateLimiter` (exact per-request timestamp log; `paceapi`'s built-in algorithms are all O(1) memory per key).
- Synchronous API (`paceapi` is `asyncio`-only).
- `clear()` for resetting individual buckets mid-window, and `storage.check()` health pings.
- Built-in Memcached, MongoDB, and Etcd backends (built-in stores are memory and Redis/Valkey; implement [`LimiterStore`][paceapi.stores.limiting.LimiterStore] for custom backends).

## New capabilities unlocked

- [FastAPI `Depends` integration with dependency-injected user keys and dynamic plan rates](../learn/rate-limiting/by-user.md)
- [`TokenBucket` and post-execution `Meter` budgets with debt repayment](../recipes/token-budget.md)
- [Failure-only counting (`count="failures"`) and WebSocket limits](../learn/rate-limiting/counting.md)
- [Built-in `store_timeout`, circuit-breaker `store_cooldown`, and in-memory `fallback`](../learn/rate-limiting/failure-modes.md)
