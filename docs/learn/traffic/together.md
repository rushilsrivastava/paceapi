# Middleware order

When combining traffic management, rate limiting, and response caching, middleware order determines what each layer sees.

```python
--8<-- "examples/traffic_together.py:parts"
```

```python
--8<-- "examples/traffic_together.py:order"
```

Because `app.add_middleware()` wraps outer layers last, read the block above **bottom-to-top** to trace an inbound request:

```
Client
  → CORSMiddleware (if used)
  → Auth middleware (if LoadShedding priority reads authenticated user)
  → LoadSheddingMiddleware
  → DeadlineMiddleware
  → PaceMiddleware
  → CoalescingMiddleware
  → ResponseCacheMiddleware (if used)
  → Session / cookie-setting middleware (if used)
  → ConcurrencyMiddleware
  → App & route decorators
```

Full example: [`examples/traffic_together.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/traffic_together.py) (every ordering property below is verified by `tests/examples/test_traffic_examples.py`).

## Rationale for each layer

1. **`LoadSheddingMiddleware` outermost** (inside only CORS and any auth middleware needed by `priority`): shed traffic fails cheaply before consuming rate limits or concurrency slots, while `in_flight` accounts for every request held anywhere in the stack.
2. **`DeadlineMiddleware` outside all waiting layers:** covers time spent waiting on rate-limit stores, coalescing leaders, and concurrency queues so queued requests still time out with `504` on schedule.
3. **`PaceMiddleware` outside coalescing and response caching:** ensures every inbound request is counted against the caller's rate limit, even when served from cache or coalesced.
4. **`CoalescingMiddleware` outside `ResponseCacheMiddleware` and `ConcurrencyMiddleware`:** coalesced callers never consume concurrency slots, and concurrent cache misses perform a single cache lookup, app execution, and cache write.
5. **Session / cookie middleware inside `CoalescingMiddleware`:** ensures `Set-Cookie` is visible to coalescing so personalized responses are never shared across callers.
6. **`ConcurrencyMiddleware` innermost:** protects downstream resources (DB pools, worker capacity) directly in front of the app.

## With a response cache

Place [`ResponseCacheMiddleware`](../caching/responses.md#app-wide-response-cache-middleware) directly **inside** `CoalescingMiddleware`. On an expired entry under a 100-request burst, coalescing collapses the burst into 1 cache miss, 1 app call, and 1 cache write; reversing them causes 100 cache reads and 100 writes.

## Route-level decorators

Route decorators (`@limit.held()`, `@deadline.enforced()`, `@ns.response()`, and FastAPI `Depends(limiter.limit(...))`) execute inside all middleware. Requests satisfied by `CoalescingMiddleware` or `ResponseCacheMiddleware` never reach route decorators—do not put routes that require per-request metering/billing behind coalescing or public response caching.

## Multi-worker note

Concurrency limits, deadlines, load shedding, and coalescing are all **process-local**. Only rate limits and caches backed by [`RedisStore`](../rate-limiting/stores.md#redis-and-valkey) share state across workers.
