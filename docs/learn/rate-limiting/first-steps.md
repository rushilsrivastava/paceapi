# Quickstart

Attach a rate limit to a FastAPI route and inspect the response headers.

## Installation

```bash
pip install "paceapi>=0.1.0a1"
```

Or with uv: `uv add "paceapi>=0.1.0a1"`. Specifying the pre-release version allows pip and uv to resolve the alpha build.

Requirements: Python 3.12+, Starlette 0.44+ (installed automatically), and FastAPI 0.115.7+ if using FastAPI dependencies.

!!! note "Installing before PyPI release"

    Until `0.1.0a1` is published to PyPI, install directly from GitHub:
    `pip install git+https://github.com/rushilsrivastava/paceapi`.

## Limiting a route

```python
--8<-- "examples/quickstart.py"
```

- `Limiter()` holds your store, algorithm, and default settings. Create one instance per app.
- `limiter.limit("5/minute")` returns a FastAPI dependency that enforces the rate.
- `dependencies=[Depends(...)]` runs the limit before the endpoint; requests over the limit never reach your handler.

With no `key=` specified, callers are keyed by [`client_ip`][paceapi.keys.client_ip]. See [Keys](keys.md) for proxy/Unix-socket setups and [Limiting by user](by-user.md) for account-based limits.

## Response headers and 429 errors

Allowed responses include rate limit status headers:

```http
HTTP/1.1 200 OK
X-RateLimit-Limit: 5
X-RateLimit-Remaining: 4
X-RateLimit-Reset: 60
```

Once the limit is exceeded, `paceapi` raises `RateLimitExceeded` (HTTP 429):

```http
HTTP/1.1 429 Too Many Requests
Retry-After: 45
X-RateLimit-Limit: 5
X-RateLimit-Remaining: 0
X-RateLimit-Reset: 60

{"detail": "Rate limit exceeded. Try again in 45 seconds."}
```

See [Headers and errors](headers-and-errors.md) to customize headers, status responses, or OpenAPI docs.

## Rate syntax

| Syntax | Meaning |
|---|---|
| `"5/minute"` | 5 requests per minute |
| `"100 per hour"` | 100 requests per hour |
| `"10/30 seconds"` | 10 requests per 30 seconds |
| `Rate(10, 30 * SECOND)` | Equivalent explicit object |

Supported units: `second`, `minute`, `hour`, and `day`. Invalid rates raise [`InvalidRateError`][paceapi.errors.InvalidRateError] immediately when `limit()` is called (at app startup, not on the first request).

## Algorithms and stores

- **Algorithm:** Defaults to [`SlidingWindow`][paceapi.ratelimit.algorithms.SlidingWindow]. Pass `Limiter(algorithm=...)` to use `FixedWindow` or `TokenBucket` instead (see [Algorithms](../../concepts/algorithms.md)).
- **Store:** Defaults to in-memory storage, suitable for single-process apps, development, and tests. For multi-worker deployments, pass a shared [`RedisStore`][paceapi.stores.redis.RedisStore] (see [Stores](stores.md)).
