# paceapi

Rate limiting, caching and traffic management for Starlette and FastAPI.
Async-native, strictly typed, and built on one dependency: Starlette.

!!! warning "Alpha"

    Rate limiting for FastAPI is ready to try. Caching and traffic management
    are planned. The API may change without notice until `1.0`.

## A limit in a few lines

```python
--8<-- "examples/quickstart.py"
```

Each caller gets five searches a minute. Every response carries headers that
say how many are left, and the sixth request is answered with a 429 that says
how long to wait.

[First steps](learn/rate-limiting/first-steps.md) walks through it.

## What works today

- **Limits where FastAPI takes dependencies:** on a route, a router or the
  whole app.
- **Keys that know who is calling:** the caller's address, a header, or any
  dependency of your own, such as the signed-in user. See
  [Keys](learn/rate-limiting/keys.md) and
  [Limiting by user](learn/rate-limiting/by-user.md).
- **A rate for each plan**, several rates at once, one allowance shared across
  routes, and requests that count for more than one. See
  [Several limits](learn/rate-limiting/several-limits.md).
- **Three algorithms:** sliding window, fixed window and token bucket. See
  [Algorithms](concepts/algorithms.md).
- **Counts shared by every process** through Redis or Valkey, in one round
  trip for each limit. See [Stores](learn/rate-limiting/stores.md).
- **A store in trouble costs little:** a timeout, a rest for a store that
  keeps failing, and a fallback store. See
  [Failure modes](learn/rate-limiting/failure-modes.md).
- **Counting what matters:** a meter for costs known only afterwards, limits
  that count only failed requests, and limits on each WebSocket message. See
  [Counting what matters](learn/rate-limiting/counting.md).
- **In your API's documentation:** a limited route can show its 429 in
  OpenAPI, and the IETF draft's `RateLimit` headers are there to try. See
  [Headers and errors](learn/rate-limiting/headers-and-errors.md).
- **Watching it work:** an observer is told of every decision and every store
  failure, and one for OpenTelemetry is included. See
  [Observability](learn/observability.md).
- **Plain Starlette too:** middleware for a limit on the whole app, a
  decorator for one endpoint, and rate limit headers on every response. See
  [Without FastAPI](learn/rate-limiting/starlette.md).
- **Tests without sleeping.** See
  [Testing your app](learn/rate-limiting/testing.md).

## Coming from slowapi

[Migrating from slowapi](migrating/slowapi.md) says what each thing you wrote
becomes, and what behaves differently.

## What is planned

- **Caching** for functions and HTTP responses, organised by namespace so
  related entries are invalidated together.
- **Traffic management:** concurrency limits, deadlines and load shedding.

## Design goals

- Async-native, with no blocking storage calls on the event loop.
- Strictly typed, and checked with both pyright and mypy.
- One required dependency: Starlette.
- Small, readable modules with protocol-based extension points.
