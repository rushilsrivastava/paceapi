# Production API stack

This recipe combines rate limiting, caching, and traffic management in a single FastAPI service:

- **Public endpoints** (`/catalog`) are coalesced and cached at the middleware layer before reaching the application.
- **Authenticated endpoints** (`/me/projects`) bypass the public cache, enforce per-user rate limits, cache typed Pydantic models per user, and automatically invalidate on writes.
- **Expensive endpoints** (`/me/export`) add a per-user concurrency limit and a tighter route-level deadline.
- **Health checks** (`/healthz`) are exempt from load shedding so orchestrators do not evict busy instances.

## Primitives

Create the shared instances once (with `RedisStore` in multi-worker deployments):

```python
--8<-- "examples/production_api.py:primitives"
```

## Authentication and shedding priority

`LoadSheddingMiddleware` classifies requests before routing or FastAPI dependencies run, so `priority` reads only from the `HTTPConnection`:

```python
--8<-- "examples/production_api.py:auth"
```

## Middleware order

Starlette runs middleware added last on the outside. Requests flow top-to-bottom from `LoadSheddingMiddleware` down to `ConcurrencyLimitMiddleware`:

```python
--8<-- "examples/production_api.py:middleware"
```

See [Middleware order](../learn/traffic/together.md) for why each layer sits where it does.

## Routes

```python
--8<-- "examples/production_api.py:routes"
```

## Key details

- **Shed requests never consume rate limits.** Because `LoadSheddingMiddleware` runs outside `RateLimitMiddleware`, shedding anonymous callers under load does not burn their quota.
- **Coalescing wraps the response cache.** Concurrent requests on a cold `/catalog` cache trigger one cache read, one app call, and one cache write.
- **Coalesced requests count once against route limits.** Concurrent identical `GET /me/projects` requests from one token share one response, so the route's per-user limit counts the burst once. `RateLimitMiddleware` sits outside coalescing and counts every request.
- **Authenticated requests bypass the public cache.** `ResponseCacheMiddleware` skips requests with `Authorization` or `Cookie` headers by default, leaving `/me/projects` to route-level auth and per-user `@users.cached`.
- **Route decorators stack inner-to-outer.** `@export_concurrency.held(key="user")` sits outside `@export_deadline.enforced()`, so the slot is always released when the deadline cancels the endpoint.

Full source: [`examples/production_api.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/production_api.py).
