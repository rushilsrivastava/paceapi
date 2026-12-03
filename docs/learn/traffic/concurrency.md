# Concurrency limits

While rate limits bound *frequency* (requests per period), concurrency limits bound *in-flight parallelism*—protecting finite resources like database connection pools, slow upstreams, or worker memory.

## Route-level concurrency limits

```python
--8<-- "examples/concurrency_limit.py:imports"
```

```python
--8<-- "examples/concurrency_limit.py:limits"
```

```python
--8<-- "examples/concurrency_limit.py:held"
```

Place `@limit.held()` below the route decorator. A slot is acquired before the endpoint runs and released when it completes. Placed above the route decorator it has no effect and raises no error, because FastAPI has already registered the undecorated endpoint.

**Slots are acquired after route dependencies resolve.** A request that fails authentication never takes a slot, but anything a `Depends(...)` opens (such as a database session) is not bounded by the limit: 30 concurrent requests against `ConcurrencyLimit(10)` still open 30 sessions. Open the protected resource inside the endpoint, or use [`ConcurrencyLimitMiddleware`](#app-wide-middleware), which acquires before the app runs.

Full example: [`examples/concurrency_limit.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/concurrency_limit.py).

## Rejection response (503)

When no slot is available, `paceapi` raises [`ConcurrencyLimitExceeded`][paceapi.traffic.exceeded.ConcurrencyLimitExceeded] (an `HTTPException`, customizable via exception handler), returning HTTP 503 with `Retry-After` (default `1`s, configurable via `retry_after=`):

```json
{"detail": "Too many requests in flight. Try again in 1 second."}
```

## Bounded queueing (`wait=`)

Pass `wait=` (seconds) to queue requests briefly in strict FIFO order instead of rejecting immediately. Cancelled waiters leave the queue right away. Keep `wait=` short—queued requests keep open sockets and route dependencies alive while waiting.

## Per-caller concurrency limits (`key=`)

Pass `key=` (an endpoint parameter name or callable over endpoint parameters) to enforce an independent concurrency limit per caller (e.g., 2 concurrent exports per user).

- Returning `None` raises [`MissingKeyError`][paceapi.errors.MissingKeyError] by default; pass `on_missing_key="skip"` to bypass the limit for missing keys.
- State is only stored while a caller has active or queued requests, so idle callers consume zero memory.

With `on_missing_key="skip"`, a request whose key is `None` runs without taking a slot:

```python
--8<-- "tests/examples/test_traffic_options.py:held-skip"
```

## Slot release lifecycle

- **Endpoints returning plain values/models:** released when the endpoint returns.
- **Endpoints returning a `Response` / `StreamingResponse`:** released after the final body chunk and background task complete, or when the client disconnects.
- **Cancelled or errored requests:** always released before request exit.
- **Sync (`def`) endpoints:** run in a worker thread that cannot be cancelled, so the slot stays held until the thread finishes, even if the request was cancelled first (for example by a deadline).

When combining with [`@ns.response`][paceapi.cache.namespace.Namespace.response], place `@ns.response` **above** `@limit.held()` so cache hits do not consume concurrency slots.

## App-wide middleware

```python
--8<-- "examples/traffic_together.py:concurrency"
```

[`ConcurrencyLimitMiddleware`][paceapi.integrations.starlette.ConcurrencyLimitMiddleware] (imported from `paceapi.integrations.starlette`) takes a `ConcurrencyLimit` such as `busy = ConcurrencyLimit(50, wait=0.5)` and caps in-flight HTTP requests across the whole app (releasing after the last response byte). Its `key=` receives the `HTTPConnection` (e.g., `client_ip` or `RequestHeader`). WebSockets pass through untouched.

The middleware's 503 is generated outside the app, so app exception handlers are not invoked (unlike `@limit.held()`). To exempt a route such as a health check, see [Always-answered routes](together.md#always-answered-routes).

## Scope and limitations

- **Process-local:** With 4 workers, a limit of 10 permits up to 40 in-flight requests total—size limits per worker.
- **Generators and WebSockets:** `@limit.held()` rejects async-generator endpoints and WebSockets at decoration time (return `StreamingResponse` to stream under a concurrency limit).
- **Observability:** Rejections are not sent to observers; inspect `limit.in_flight` for current usage.

## Testing and standalone usage

- Disable in tests with `with limit.disabled():` or `ConcurrencyLimit(10, enabled=False)`.
- Acquire manually outside HTTP routes with `slot = await limit.acquire()` (returns `None` when saturated) and `slot.release()` (see [`ConcurrencyLimit`][paceapi.traffic.concurrency.ConcurrencyLimit]).

`enabled=` can be set from configuration:

```python
--8<-- "tests/examples/test_traffic_options.py:concurrency-enabled"
```

Code that acquires a slot itself can raise `ConcurrencyLimitExceeded` when none is free, adding response headers with `headers=`:

```python
--8<-- "tests/examples/test_traffic_options.py:concurrency-exceeded"
```
