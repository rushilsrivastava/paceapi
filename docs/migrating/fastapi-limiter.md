# Migrating from `fastapi-limiter`

Guide for migrating FastAPI rate limits from [fastapi-limiter](https://github.com/long2ice/fastapi-limiter) (both `v0.1.x` Redis Lua and `v0.2.x` `pyrate_limiter` releases) to `paceapi`.

See [Migrating to `paceapi`](index.md#general-differences-across-all-migrations) for shared defaults (no globals, Redis cutover, fail-open behavior).

## API mapping

| `fastapi-limiter` | `paceapi` |
|---|---|
| `await FastAPILimiter.init(redis)` (`v0.1.x`) | `limiter = Limiter(RedisStore(client))` (no startup hook) |
| `Limiter(Rate(2, Duration.SECOND * 5))` (`v0.2.x` `pyrate_limiter`) | `Limiter()` + `Rate(2, 5 * SECOND)` or `"2/5 seconds"` |
| `Depends(RateLimiter(times=2, seconds=5))` (`v0.1.x`) | `Depends(limiter.limit(Rate(2, 5 * SECOND)))` |
| `Depends(RateLimiter(limiter=limiter))` (`v0.2.x`) | `Depends(limiter.limit("2/5 seconds"))` |
| `identifier=` callable | `key=` (supports full FastAPI dependency injection; see [Limiting by user](../learn/rate-limiting/by-user.md)) |
| `callback=` on exceed | Exception handler on [`RateLimitExceeded`][paceapi.ratelimit.exceeded.RateLimitExceeded] ([Headers and errors](../learn/rate-limiting/headers-and-errors.md#customizing-429-responses)) |
| `WebSocketRateLimiter` | `Depends(limiter.limit(...))` for handshakes + `Depends(limiter.meter(...))` for per-message limits ([WebSockets](../recipes/websockets.md)) |

## Migrated app example

Limiter setup:

```python
--8<-- "examples/from_fastapi_limiter.py:setup"
```

Dependency-based caller key (replacing `identifier=`):

```python
--8<-- "examples/from_fastapi_limiter.py:identifier"
```

Custom 429 response (replacing `callback=`):

```python
--8<-- "examples/from_fastapi_limiter.py:callback"
```

Limited routes:

```python
--8<-- "examples/from_fastapi_limiter.py:routes"
```

Full example: [`examples/from_fastapi_limiter.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/from_fastapi_limiter.py).

## Behavioral differences

- **Auth runs before counting:** Because `key=` is resolved as a FastAPI dependency, unauthenticated requests fail with `401` before consuming quota or touching Redis.
- **Standard headers enabled by default:** Allowed responses include `X-RateLimit-Limit`, `X-RateLimit-Remaining`, and `X-RateLimit-Reset` (`429` includes `Retry-After`). A request let through by a failed store carries none. An endpoint that returns a `Response` directly needs `RateLimitMiddleware` for them ([details](../learn/rate-limiting/headers-and-errors.md#headers-on-custom-response-and-error-responses)).
- **Trusted proxy & IPv6 safety:** Unlike naive `X-Forwarded-For` header reads, `ClientIP` only trusts `X-Forwarded-For` from explicitly listed `trusted_proxies` and groups IPv6 clients by `/64` ([Keys](../learn/rate-limiting/keys.md)).
- **Built-in resilience:** `store_timeout`, circuit-breaker `store_cooldown`, and `fallback=MemoryStore()` protect your API during Redis outages ([Failure modes](../learn/rate-limiting/failure-modes.md)).
- **WebSocket support without manual bucket wiring:** Connection handshakes and message loops use the same `Limiter` and `Meter` APIs.
