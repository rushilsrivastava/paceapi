# Observability

`Limiter` and `Cache` emit structured events to user-supplied observers, keeping `paceapi` decoupled from specific logging, metrics, or tracing backends.

## Custom limiter observers

Implement `on_decision` and `on_store_error`:

```python
--8<-- "examples/logging_observer.py:observer"
```

Attach the observer when creating the limiter:

```python
--8<-- "examples/logging_observer.py:limiter"
```

Observer contract:

- **Fast and non-blocking:** Runs synchronously on the request path. Offload slow I/O.
- **Never raise:** Exceptions are caught, rate-limited logged on `paceapi` (at most once per minute), and do not affect requests.
- **Synchronous methods only:** `Limiter` rejects `async def` observer methods at construction time.

## Event model

### `DecisionEvent`

[`DecisionEvent`][paceapi.observe.DecisionEvent] exposes `scope`, `cost`, `decision` ([`Decision`][paceapi.stores.limiting.Decision]), `key`, and `forced`.

`cost` and `forced` distinguish three operation kinds:

| `cost` | `forced` | Kind | Meaning |
|---|---|---|---|
| `> 0` | `False` | `count` | Standard admission check (`decision.allowed` indicates pass/deny) |
| `0` | any | `look` | Zero-cost peek (used on entry by `Meter` and `count="failures"`) |
| `> 0` | `True` | `charge` | Unconditional post-execution charge (`Meter.charge`, failure recording) |

To count rejected requests, count `count` events (`cost > 0 and not forced`) where `not decision.allowed`. Notes:

- Denied [`Meter.hit`][paceapi.ratelimit.meter.Meter.hit] calls (e.g., WebSocket messages) are included.
- Zero-cost limits that deny a caller in debt emit `look`, not `count`.
- Disabled limiters and requests skipped via `on_missing_key="skip"` emit no events.

### `StoreErrorEvent`

[`StoreErrorEvent`][paceapi.observe.StoreErrorEvent] fires whenever a store fails to evaluate a limit, carrying `error`, `outcome` (`"allow"`, `"deny"`, `"raise"`, or `"fallback"`), and `asked`:

- `asked=True`: an actual store call failed (log or alert on these to avoid log floods).
- `asked=False`: the circuit breaker was open and bypassed the store; `error` carries the last store error (see [Failure modes](rate-limiting/failure-modes.md)).
- Events are per store operation, not per HTTP request: a failing primary + failing fallback emits two events, and meters/failure limits call the store on both entry and exit. When `outcome="fallback"`, a separate `DecisionEvent` follows from the fallback store.

## OpenTelemetry

[`OTelObserver`][paceapi.integrations.otel.OTelObserver] exports rate limit decisions and store errors as OpenTelemetry metrics and span attributes:

```python
--8<-- "examples/otel_metrics.py:limiter"
```

Requires `opentelemetry-api>=1.20.0` (bundled with recent FastAPI, or install `pip install "paceapi[otel]"`). Configure your OpenTelemetry SDK and exporter normally; until configured, the API is a near-zero-cost no-op. A single `OTelObserver` instance can be shared across limiters.

| Instrument | Attributes |
|---|---|
| `paceapi.rate_limit.decisions` | `paceapi.rate_limit.scope`, `paceapi.rate_limit.rate` (e.g. `100/60s`), `paceapi.rate_limit.result` (`allowed` \| `denied`), `paceapi.rate_limit.kind` (`count` \| `look` \| `charge`) |
| `paceapi.rate_limit.store.errors` | `paceapi.rate_limit.store.outcome` (`allow` \| `deny` \| `raise` \| `fallback`), `paceapi.rate_limit.store.asked`, `error.type` |
| `paceapi.rate_limit.store.duration` (histogram, seconds) | `error.type` on failed calls only |

Denied requests also attach `paceapi.rate_limit.result`, `paceapi.rate_limit.scope`, and `paceapi.rate_limit.rate` to the active span when tracing is enabled.

Cardinality and instrumentation notes:

- **Caller `key` is never a metric attribute** (prevents unbounded cardinality; log `event.key` in a custom observer if needed).
- **Keep `scope` low-cardinality:** Default route scopes use route templates (`GET /items/{item_id}`), not concrete paths; avoid putting IDs in custom `scope=` strings.
- **Dynamic rates:** Pass `OTelObserver(rate=False)` if per-customer rates would create high cardinality. For multi-rate limits, `rate` reports the tightest rate.
- **Store latency:** `paceapi.rate_limit.store.duration` records each store call end to end (connection checkout, send, and reply), excluding time queued for a pool slot. It is sourced from `store_seconds` on both event types, which is `None` for in-memory stores. Buckets span 0.5 ms to 5 s; on `opentelemetry-api<1.30` the instrument cannot advise its own buckets, so configure them with an SDK view. Instrument your Redis client directly for a per-command breakdown.

With per-customer rates, leave the rate attribute off:

```python
--8<-- "tests/examples/test_rate_limit_options.py:otel-rate"
```

## Observing caches

`Cache(observers=[...])` accepts [`CacheObserver`][paceapi.observe.CacheObserver] instances implementing synchronous `on_cache` and `on_cache_error` (distinct method names so one observer class can monitor both a limiter and a cache).

Events ([`CacheEvent`][paceapi.observe.CacheEvent], [`CacheErrorEvent`][paceapi.observe.CacheErrorEvent]) report `namespace`, `entity`, `resource`, and [`CacheOutcome`][paceapi.observe.CacheOutcome]. A `CacheErrorEvent` also reports the `operation` that failed and its `source`: the `store`, a `serializer`, or a cached `function` that failed in a background refresh. Compute hit rate per namespace using `hit / (hit + miss + stale)`; avoid indexing metrics by high-cardinality `entity` IDs.

Note: `OTelObserver` currently instruments `Limiter` only, not `Cache`.
