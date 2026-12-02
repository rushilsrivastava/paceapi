# paceapi

Rate limiting, caching and traffic management for Starlette and FastAPI.
Async-native, strictly typed, and built on one dependency: Starlette.

!!! warning "Alpha"

    Rate limiting, caching and traffic management are ready to try. The API
    may change without notice until `1.0`.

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

And for caching:

- **A place for every value:** a namespace, an entity within it and a
  resource. See [First steps](learn/caching/first-steps.md).
- **Functions**, kept by the arguments you name. See
  [Caching functions](learn/caching/functions.md).
- **Responses**, looked for only after authentication has run, with `ETag`,
  `Cache-Control`, `Vary` and `Cache-Status` done for you. See
  [Caching responses](learn/caching/responses.md).
- **In front of the whole app**, for what is the same for everyone. See
  [In front of the whole app](learn/caching/responses.md#in-front-of-the-whole-app).
- **In Redis, in memory, or both**, with a copy of what is read from Redis
  kept in memory for a moment. See
  [Where values are kept](learn/caching/first-steps.md#where-values-are-kept).
- **Invalidation in one step**, from one user's one resource up to the whole
  cache. See [Invalidation](learn/caching/invalidation.md).
- **Deploys that clear nothing**, and models that can change. See
  [Deploys and schema changes](learn/caching/deploys.md).
- **A function's value made once**, however many ask for it together, and
  one served while the next is made. See
  [Stampedes and stale values](learn/caching/stampedes.md).

## Traffic

A rate limit says how often. These four are for what it cannot say:

- **Only so many at once**, for a route, for each caller or for the whole
  app. See [Concurrency limits](learn/traffic/concurrency.md).
- **Only so long**, and then the work is cancelled and the caller answered
  504. See [Deadlines](learn/traffic/deadlines.md).
- **The least important first**, when a process has more to do than it can.
  See [Load shedding](learn/traffic/load-shedding.md).
- **The same thing at the same moment, made once.** See
  [Coalescing](learn/traffic/coalescing.md).

[Putting them together](learn/traffic/together.md) says in which order they
go.

## Coming from another library

[Migrating from slowapi](migrating/slowapi.md) and
[Migrating from fastapi-cache2](migrating/fastapi-cache2.md) say what each
thing you wrote becomes, and what behaves differently.

## Design goals

- Async-native, with no blocking storage calls on the event loop.
- Strictly typed, and checked with both pyright and mypy.
- One required dependency: Starlette.
- Small, readable modules with protocol-based extension points.
