# Headers, errors, and OpenAPI

## Response headers

| Header | Meaning |
|---|---|
| `X-RateLimit-Limit` | Maximum requests allowed per period |
| `X-RateLimit-Remaining` | Remaining requests in the current window |
| `X-RateLimit-Reset` | Relative seconds until the full allowance resets (clock-skew independent) |
| `Retry-After` | On `429` responses only: whole seconds to wait before retrying |

When multiple limits apply to a request, headers report the limit closest to exhaustion.

## Headers on custom `Response` and error responses

A route-level FastAPI dependency attaches headers to responses that FastAPI constructs from return values, but FastAPI bypasses dependency response headers when an endpoint returns a `Response` instance directly or raises an error. The limit still runs; only the headers are omitted.

Add [`RateLimitMiddleware`][paceapi.integrations.starlette.RateLimitMiddleware] (with or without global `rates=`) to attach rate limit headers to all responses except unhandled 500s and requests let through by a failed store (see [Failure modes](failure-modes.md)):

```python
--8<-- "examples/every_response.py:middleware"
```

## Disabling or customizing headers

Pass `Limiter(header_style=None)` to omit `X-RateLimit-*` headers (`429` responses still send `Retry-After`).

To emit a custom header format, implement [`HeaderStyle`][paceapi.ratelimit.headers.HeaderStyle] (a `headers(decision)` method) and pass it to `Limiter(header_style=...)`.

## IETF `RateLimit` headers

To send the IETF draft headers instead of `X-RateLimit-*`, pass `IETFRateLimitHeaders()`:

```python
--8<-- "examples/openapi_429.py:ietf"
```

| Header | Example & meaning |
|---|---|
| `RateLimit-Policy` | `"100/60s";q=100;w=60` — policy name, quota (`q`), window in seconds (`w`) |
| `RateLimit` | `"100/60s";a=42;w=18` — available units (`a`), seconds (`w`) |

The `w` parameter in `RateLimit` is `retry_after` on `429` responses, `reset_after` on allowed responses (up to two periods under sliding window), and omitted when nothing is consumed. Sub-second periods omit `w` because the draft uses integer seconds (see [`IETFRateLimitHeaders`][paceapi.ratelimit.headers.IETFRateLimitHeaders]).

!!! warning "Experimental"

    Follows `draft-ietf-httpapi-ratelimit-headers-12` (November 2026). Syntax may change in future releases as the draft evolves. `X-RateLimit-*` remains the default.

## Customizing 429 responses

Exceeded limits raise [`RateLimitExceeded`][paceapi.ratelimit.exceeded.RateLimitExceeded], a subclass of `starlette.exceptions.HTTPException`.

Register an exception handler on `RateLimitExceeded` (note: handlers registered for `fastapi.HTTPException` will not catch it because `paceapi` does not depend on FastAPI; middleware-level 429s from `RateLimitMiddleware` also bypass app exception handlers):

```python
--8<-- "examples/per_user.py:handler"
```

Preserve `error.headers` so clients receive `Retry-After`. Inspect `error.decision` for structured rate limit metadata.

Code that calls [`limiter.hit()`][paceapi.ratelimit.limiter.Limiter.hit] itself can raise the same error, passing the headers to send:

```python
--8<-- "tests/examples/test_rate_limit_options.py:raise-exceeded"
```

## OpenAPI documentation

FastAPI dependencies cannot declare OpenAPI responses automatically. Use [`too_many_requests`][paceapi.integrations.fastapi.too_many_requests] with FastAPI's `responses=` argument on a route, router, or app:

```python
--8<-- "examples/openapi_429.py:documented"
```

- Pass multiple limiters if a route uses more than one: `too_many_requests(app_limiter, route_limiter)`.
- Merge with other responses inline: `responses={**too_many_requests(limiter), 404: {"description": "Not found"}}`.
- Route-level `responses` overrides router/app-level `429` definitions. If you use a custom `RateLimitExceeded` handler, document it under integer key `429` to replace the default schema cleanly.
