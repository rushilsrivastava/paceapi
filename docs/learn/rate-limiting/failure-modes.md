# Failure modes

Network stores can time out or go down. `Limiter` isolates store failures so a Redis outage does not cascade into an API outage. (The in-memory store has no network I/O and is never timed.)

## Default behavior

- **Per-call timeout (`store_timeout=1.0`):** Store calls (including TCP/TLS connect) time out after 1 second.
- **Fail open (`on_store_error="allow"`):** Requests that cannot be checked are allowed through. Their responses carry no rate limit headers, since nothing was counted.
- **Circuit breaker (`store_cooldown=1.0`):** One or two isolated errors only affect those requests. Three consecutive failures open the circuit breaker: one probe request at a time tests the store with exponential backoff from `1/32`s up to `store_cooldown`, while concurrent requests bypass the store immediately without waiting. The first successful probe closes the circuit breaker.

Note: a timed-out call may still have reached Redis and incremented the bucket.

## Preventing false positives

Two conditions look like slow responses from inside a request but are not store failures:

- **Connection-pool queueing:** `RedisStore` limits concurrent in-flight calls and queues excess burst traffic. `store_timeout` starts only after a call leaves the queue, so bursts do not trip the circuit breaker. Calls that waited longer than `store_timeout` in the queue log a warning (at most once per minute).
- **Event-loop saturation:** Timeouts are measured across 32 ticks; a single event-loop stall advances only one tick rather than burning the whole budget. As a trade-off, on a continuously saturated event loop, real timeouts take longer than `store_timeout`.

## Limitations and edge cases

- **Slow-but-succeeding store:** Calls completing under `store_timeout` do not trip the circuit breaker or fallback. Pair with a request [`Deadline`](../traffic/deadlines.md) to bound total queue + call latency.
- **Partial cluster hangs:** Three *consecutive* failures are required to open the circuit breaker; if only one cluster shard hangs while others succeed, requests hitting that shard each wait `store_timeout`.
- **External timeouts shorter than `store_timeout`:** If an external timeout cancels requests before `store_timeout` fires, cancellation is treated as a client disconnect and never trips the circuit breaker. Keep `store_timeout` shorter than outer timeouts, or use [`Deadline`](../traffic/deadlines.md) (which counts cancellations against the store once the store has used at least half of the request's budget).
- **Shielded post-execution charges:** `Meter.charge` and `count="failures"` charges finish even if the caller disconnects. Their store call is bounded by `store_timeout`, though queue wait is unbounded—avoid `store_timeout=None` with shielded charges.

## In-memory fallback

Pass `fallback=MemoryStore()` to keep enforcing process-local limits while the primary store is unavailable:

```python
--8<-- "examples/redis_fallback.py:limiter"
```

Full example: [`examples/redis_fallback.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/redis_fallback.py).

During an outage, each worker enforces the limit locally (4 workers = up to 4x the global limit). Once the primary store recovers, traffic switches back automatically and fallback entries expire. If the fallback also fails, `on_store_error` applies.

## Failing closed or raising

- `on_store_error="deny"`: rejects requests with HTTP 429 (`Retry-After: 1`) when no store can count them.
- `on_store_error="raise"`: propagates the store exception (`TimeoutError` on timeout, or [`StoreUnavailableError`][paceapi.errors.StoreUnavailableError] when the circuit breaker is open).

Set the policy when creating the limiter:

```python
--8<-- "tests/examples/test_rate_limit_options.py:deny"
```

## Configuration reference

| Parameter | Default | Description |
|---|---|---|
| `store_timeout` | `1.0` | Max seconds per store call once dequeued (`None` disables timeout) |
| `store_cooldown` | `1.0` | Max circuit-breaker backoff between probes in seconds (`None` disables circuit breaker) |
| `fallback` | `None` | Secondary store used when the primary fails |
| `on_store_error` | `"allow"` | Policy when no store succeeds: `"allow"`, `"deny"`, or `"raise"` |

Set `store_timeout` above your worst-case normal latency including fresh TCP+TLS handshakes (e.g., `0.25`s for same-VPC Redis). If `store_timeout` is shorter than connection setup, timed-out attempts never establish a reusable connection.

With `store_timeout=None`, a hung probe allows another probe after `store_cooldown` elapses.

## Logging and observers

- Under `"allow"` and `"deny"`, store failures are logged on the `paceapi` logger while failing; recovery is logged after the store stays healthy for a minute. Under `"raise"`, unhandled failures are not logged (fallback-covered failures still are).
- An outage that requests are answered through is logged at `WARNING`: `"allow"`, or a request counted by the fallback store. One that stops requests is logged at `ERROR`: `"deny"`, or, under any policy, a request whose deadline passed during the store call.
- Each store's outage is logged at most once per minute at each level, so a warning does not hold back an error.
- Every failure and circuit-breaker bypass also emits a [`StoreErrorEvent`][paceapi.observe.StoreErrorEvent] to configured observers (with `asked=False` on circuit-breaker bypasses). See [Observability](../observability.md).
