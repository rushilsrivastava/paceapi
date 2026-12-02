# API reference

Everything most code needs is importable from `paceapi` itself: `Limiter`,
`Cache`, `ConcurrencyLimit`, `Deadline`, `LoadShedder`, `Rate`, the unit
constants, the keys, `Decision`, the three algorithms, `MemoryStore`,
`TieredStore` and the errors. The middleware is in
`paceapi.integrations.starlette`. The sections below document those names
where they are defined, along with the extension points.

## Limiter

::: paceapi.ratelimit.limiter

::: paceapi.ratelimit.meter

## Cache

::: paceapi.cache.cache

::: paceapi.cache.namespace
    options:
      inherited_members: true
      merge_init_into_class: false
      show_bases: false

::: paceapi.cache.serializers

## Traffic

::: paceapi.traffic.concurrency

::: paceapi.traffic.timeout

::: paceapi.traffic.shed

::: paceapi.traffic.exceeded

## FastAPI

::: paceapi.integrations.fastapi

## Starlette

::: paceapi.integrations.starlette

## Keys

::: paceapi.keys

## Headers and the 429 error

::: paceapi.ratelimit.headers

::: paceapi.ratelimit.exceeded

## Rates

::: paceapi.rates

## Algorithms

::: paceapi.ratelimit.algorithms

## Stores

::: paceapi.stores.limiting

::: paceapi.stores.caching

::: paceapi.stores.memory

::: paceapi.stores.redis

::: paceapi.stores.tiered

## Observing

::: paceapi.observe

::: paceapi.integrations.otel

## Clocks and testing

::: paceapi.clock

::: paceapi.testing

## Errors

::: paceapi.errors
