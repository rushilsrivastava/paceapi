# Middleware order

When combining traffic management, rate limiting, and response caching, middleware order determines what each layer sees.

```python
--8<-- "examples/traffic_together.py:imports"
```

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
  → SessionMiddleware (only if authentication reads the session)
  → AuthenticationMiddleware (if used)
  → LoadSheddingMiddleware
  → DeadlineMiddleware
  → RateLimitMiddleware
  → CoalescingMiddleware
  → ResponseCacheMiddleware (if used)
  → Session / cookie-setting middleware (if used)
  → ConcurrencyLimitMiddleware
  → App & route decorators
```

Full example: [`examples/traffic_together.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/traffic_together.py) (the ordering properties below are verified by `tests/examples/test_traffic_examples.py`, and the authentication order by `tests/examples/test_traffic_options.py`).

## Rationale for each layer

1. **`LoadSheddingMiddleware` outermost** (inside only CORS and any auth middleware needed by `priority`): shed traffic fails cheaply before consuming rate limits or concurrency slots, while `in_flight` accounts for every request held anywhere in the stack.
2. **`DeadlineMiddleware` outside all waiting layers:** covers time spent waiting on rate-limit stores, coalescing leaders, and concurrency queues so queued requests still time out with `504` on schedule.
3. **`RateLimitMiddleware` outside coalescing and response caching:** ensures every inbound request is counted against the caller's rate limit, even when served from cache or coalesced.
4. **`CoalescingMiddleware` outside `ResponseCacheMiddleware` and `ConcurrencyLimitMiddleware`:** coalesced callers never consume concurrency slots, and concurrent cache misses perform a single cache lookup, app execution, and cache write.
5. **Starlette's `AuthenticationMiddleware` outside `CoalescingMiddleware`:** the signed-in user and the request's scopes are known when a request is matched, so a user's requests coalesce only with that user's own ([Signed-in users](coalescing.md#signed-in-users)). Outermost, it also serves a load shedder whose `priority` reads the user.
6. **Session / cookie middleware inside `CoalescingMiddleware`:** ensures `Set-Cookie` is visible to coalescing, so a response that sets a cookie is never shared. Callers identified by any header other than `Authorization` or `Cookie` must be listed in [`credentials=`](coalescing.md#request-matching-rules).

    **Exception — authentication that reads the session:** an authentication backend that reads `request.session` needs `SessionMiddleware` to run first, so `SessionMiddleware` goes outside `AuthenticationMiddleware`, and both outside `CoalescingMiddleware`. Each request's session cookie is then written from its own session, after coalescing, and is never shared. A coalesced request does not run the endpoint, so its cookie carries the session as it arrived and can overwrite what the endpoint wrote for the leader: do not coalesce a `GET` route that writes to the session ([Scoping to specific routes](coalescing.md#scoping-to-specific-routes)).
7. **`ConcurrencyLimitMiddleware` innermost:** protects downstream resources (DB pools, worker capacity) directly in front of the app.

## Always-answered routes

With the stack above, a load balancer's health check is rejected with `503` when every concurrency slot is held, and with `429` once it polls faster than the rate limit allows a single address—removing the instance from rotation exactly when capacity is tight.

Each rejecting layer has an exemption: `LoadShedder` never sheds a request whose `priority` is `None`, and `ConcurrencyLimitMiddleware` and `RateLimitMiddleware` skip requests whose `key` returns `None` when `on_missing_key="skip"`:

```python
--8<-- "examples/traffic_health_check.py:keys"
```

```python
--8<-- "examples/traffic_health_check.py:order"
```

`DeadlineMiddleware` and `CoalescingMiddleware` have no per-route exemption, and a health check needs none: it returns immediately, and one response can safely serve concurrent probes.

Full example: [`examples/traffic_health_check.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/traffic_health_check.py).

## With a response cache

Place [`ResponseCacheMiddleware`](../caching/responses.md#app-wide-response-cache-middleware) directly **inside** `CoalescingMiddleware`. On an expired entry under a 100-request burst, coalescing collapses the burst into 1 cache miss, 1 app call, and 1 cache write; reversing them causes 100 cache reads and 100 writes.

## Route-level decorators

Route decorators (`@limit.held()`, `@deadline.enforced()`, `@ns.response()`, and FastAPI `Depends(limiter.limit(...))`) execute inside all middleware. Requests satisfied by `CoalescingMiddleware` or `ResponseCacheMiddleware` never reach route decorators—do not put routes that require per-request metering/billing behind coalescing or public response caching.

**Decorator order:** Stack `@ns.response` above `@deadline.enforced()` above `@limit.held()`, all below the route decorator (placed above it, they silently do nothing). With `@enforced()` above `@held()`, time queued for a slot counts toward the deadline and a request still queued at the deadline gets `504`. Reversed, the request queues for up to `wait=` first and its deadline starts only once it holds a slot.

## Multi-worker note

Concurrency limits, deadlines, load shedding, and coalescing are all **process-local**. Only rate limits and caches backed by [`RedisStore`](../rate-limiting/stores.md#redis-and-valkey) share state across workers.
