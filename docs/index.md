# paceapi

**Rate limiting, caching, and traffic management for Starlette and FastAPI.**

Async-native, strictly typed (pyright, mypy, and ty), zero global state, and one required dependency: Starlette. It is [opinionated](concepts/defaults.md): safe defaults, and configuration mistakes raised at startup.

!!! warning "Alpha"

    Rate limiting, caching, and traffic management are ready to try. Public APIs may change before `1.0`.

## Quickstart

```python
--8<-- "examples/quickstart.py"
```

Each caller gets 5 requests per minute with standard `X-RateLimit-*` response headers; the 6th request returns `429 Too Many Requests` with `Retry-After`.

Continue to the [Rate limiting quickstart](learn/rate-limiting/first-steps.md).

## Documentation guide

| Area | Highlights | Start here |
|---|---|---|
| **Rate limiting** | FastAPI dependencies, Starlette middleware, sliding/fixed window & token bucket, Redis/Valkey, circuit-breaker failover, meters, failure counting, WebSockets, OpenAPI & OTel | [Rate limiting quickstart](learn/rate-limiting/first-steps.md) |
| **Caching** | Namespaced O(1) invalidation, `@ns.cached` functions, `@ns.response` & `ResponseCacheMiddleware`, Pydantic schema fingerprinting, release isolation, tiered L1/L2, stale-while-revalidate | [Caching quickstart](learn/caching/first-steps.md) |
| **Traffic management** | Concurrency limits with bounded queueing, route & app deadlines (`504`), priority load shedding (`503`), and `GET` request coalescing | [Concurrency limits](learn/traffic/concurrency.md) · [Middleware order](learn/traffic/together.md) |
| **Recipes** | Complete, integration-tested FastAPI applications ready to adapt | [Production API stack](recipes/production-api.md) · [Multi-tenant SaaS caching](recipes/multi-tenant-cache.md) |
| **Migrating** | Side-by-side API mappings and behavioral differences for `slowapi`, `fastapi-limiter`, `limits`, `fastapi-cache2`, `cashews`, and `aiocache` | [Migration guides](migrating/index.md) |
| **Concepts & API** | Algorithm trade-offs, consistency guarantees, opinionated defaults, microbenchmarks, and full API reference | [Algorithms](concepts/algorithms.md) · [Defaults](concepts/defaults.md) · [API reference](reference.md) |

## Practical recipes

Every code snippet in these docs is included directly from [`examples/`](https://github.com/rushilsrivastava/paceapi/tree/main/examples) or [`tests/`](https://github.com/rushilsrivastava/paceapi/tree/main/tests) and verified by the integration test suite on every commit:

- [Production API stack](recipes/production-api.md) — combining load shedding, deadlines, rate limiting, coalescing, caching, and concurrency limits
- [Multi-tenant SaaS caching](recipes/multi-tenant-cache.md) — tenant-scoped typed caching, stale-while-revalidate, release isolation, and O(1) invalidation
- [Login throttling](recipes/login.md) — layered IP + `(account, IP)` brute-force and spraying protection
- [LLM token budget](recipes/token-budget.md) — post-execution `TokenBucket` metering with streaming disconnect handling
- [WebSocket limits](recipes/websockets.md) — connection and per-message rate limiting
- [Rate limiting with `fastapi-users`](recipes/fastapi-users.md) — composing `paceapi` keys with `fastapi-users`
