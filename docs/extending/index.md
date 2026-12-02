# Extension points

`paceapi` has seven extension points. None requires subclassing: a key is a plain callable, and the rest are protocols checked structurally by your type checker.

| Extension point | Controls | Guide |
|---|---|---|
| Store ([`LimiterStore`][paceapi.stores.limiting.LimiterStore], [`CacheStore`][paceapi.stores.caching.CacheStore]) | Where counters and cached values live | [Custom stores](store.md) |
| [`Algorithm`][paceapi.stores.limiting.Algorithm] | How a rate such as `5/minute` is enforced | [Custom algorithms](algorithm.md) |
| Key function | Which caller a request is attributed to | [Keys](../learn/rate-limiting/keys.md#custom-key-functions) |
| [`Serializer`][paceapi.cache.serializers.Serializer] | How cached values become bytes | [Custom serializers](serializer.md) |
| Observer ([`LimiterObserver`][paceapi.observe.LimiterObserver], [`CacheObserver`][paceapi.observe.CacheObserver]) | What happens with each decision, cache event, and failure | [Observability](../learn/observability.md#custom-limiter-observers) |
| [`HeaderStyle`][paceapi.ratelimit.headers.HeaderStyle] | Which rate limit headers a response carries | [Custom header styles](headers.md) |
| [`Clock`][paceapi.clock.Clock] | The current time | [Testing](../learn/rate-limiting/testing.md#controlling-time-with-frozenclock) |

## Shared constraints

- **Hot path:** Keys, `Algorithm.step()`, serializers, and observers run on the request path before the response is sent. Every request pays their cost.
- **Contract tests:** The built-in stores and algorithms pass protocol-level test suites that you can run against your own implementation (see [Custom stores](store.md#contract-tests) and [Custom algorithms](algorithm.md#contract-tests)). Both examples in this section had bugs that only those suites caught.
