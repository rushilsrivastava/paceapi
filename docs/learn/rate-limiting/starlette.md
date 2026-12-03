# Starlette (without FastAPI)

`paceapi` depends only on Starlette. For plain Starlette apps—or for app-wide limits in FastAPI—import [`RateLimitMiddleware`][paceapi.integrations.starlette.RateLimitMiddleware] from `paceapi.integrations.starlette` and decorate endpoints with [`limiter.limited`][paceapi.ratelimit.limiter.Limiter.limited]:

```python
--8<-- "examples/starlette_app.py:imports"
```

For individual FastAPI routes, prefer `Depends(limiter.limit(...))`.

## App-wide middleware

[`RateLimitMiddleware`][paceapi.integrations.starlette.RateLimitMiddleware] enforces a shared HTTP limit before routing:

```python
--8<-- "examples/starlette_app.py:app"
```

Pass a list for multiple rates (`rates=["10/second", "1000/day"]`). If you mount multiple `RateLimitMiddleware` instances with the same rate and key, give each a distinct `scope` to avoid double-counting.

`cost=` sets how much each request counts for, which matters when apps share one allowance:

```python
--8<-- "tests/examples/test_rate_limit_options.py:middleware-cost"
```

Middleware behavior to account for:

- **Runs outside app exception handlers:** Middleware `429` responses and `MissingKeyError` do not pass through Starlette exception handlers. Keys used in middleware should return `None` rather than raising HTTP errors.
- **Ordering:** In `Starlette(middleware=[...])`, the first item is outermost; with `app.add_middleware(...)`, the last call is outermost. Place `CORSMiddleware` outside `RateLimitMiddleware` so browsers can read `429` responses.
- **Lazy initialization:** Starlette builds its middleware stack on first startup/request, so invalid rate strings fail at lifespan startup (`uvicorn --lifespan on` or `with TestClient(app):`) rather than import time.

## Endpoint decorator

[`limiter.limited`][paceapi.ratelimit.limiter.Limiter.limited] wraps an individual Starlette endpoint function (sync or async) or `HTTPEndpoint` method:

```python
--8<-- "examples/starlette_app.py:endpoint"
```

Each endpoint gets a bucket named after the function. Pass `scope=` to share a bucket across endpoints or to disambiguate dynamically generated handlers with the same `__name__`. Exceeded requests raise [`RateLimitExceeded`][paceapi.ratelimit.exceeded.RateLimitExceeded]; register an exception handler to customize the response (see [Headers and errors](headers-and-errors.md#customizing-429-responses)).

Endpoints that share a `scope` can each take a different `cost=` from it:

```python
--8<-- "tests/examples/test_rate_limit_options.py:limited-scope-cost"
```

## Counting only failures

Both `RateLimitMiddleware` and `@limited` support `count="failures"` and `failures={...}`:

```python
--8<-- "examples/starlette_app.py:failures"
```

On the middleware, the same options count failures across every route:

```python
--8<-- "tests/examples/test_rate_limit_options.py:middleware-failures"
```

Unlike FastAPI route dependencies, both inspect the actual HTTP response status directly and count both returned and raised error responses. See [Meters, failure counting, and WebSockets](counting.md#counting-only-failures) for details.

## Keys

Outside FastAPI, key functions receive only the `HTTPConnection` / `Request`:

```python
--8<-- "examples/starlette_app.py:key"
```

[`authenticated_user`][paceapi.keys.authenticated_user] reads the user set by Starlette's `AuthenticationMiddleware` (using `identity`, falling back to `display_name`). Place `AuthenticationMiddleware` outside `RateLimitMiddleware`. Keys that rely on FastAPI `Depends(...)` parameters are rejected when constructing `RateLimitMiddleware` or `@limited`.

A request whose key returns `None` fails with `MissingKeyError` unless the limit passes `on_missing_key="skip"`:

```python
--8<-- "tests/examples/test_rate_limit_options.py:limited-skip"
```

## Using `RateLimitMiddleware` with FastAPI

In FastAPI apps, `RateLimitMiddleware` provides both pre-routing app-wide limits and consistent rate limit headers on custom `Response` and error objects (see [Headers and errors](headers-and-errors.md#headers-on-custom-response-and-error-responses)).

Full example: [`examples/starlette_app.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/starlette_app.py).
