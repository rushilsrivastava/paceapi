# Concurrency limits

While rate limits bound *frequency* (requests per period), concurrency limits bound *in-flight parallelism*—protecting finite resources like database connection pools, slow upstreams, or worker memory.

## Route-level concurrency limits

```python
--8<-- "examples/concurrency_limit.py:limits"
```

```python
--8<-- "examples/concurrency_limit.py:held"
```

Place `@limit.held()` below the route decorator. A slot is acquired before the endpoint runs and released when it completes.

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

## Slot release lifecycle

- **Endpoints returning plain values/models:** released when the endpoint returns.
- **Endpoints returning a `Response` / `StreamingResponse`:** released after the final body chunk and background task complete, or when the client disconnects.
- **Cancelled or errored requests:** always released before request exit.

When combining with [`@ns.response`][paceapi.cache.namespace.Namespace.response], place `@ns.response` **above** `@limit.held()` so cache hits do not consume concurrency slots.

## App-wide middleware

```python
--8<-- "examples/traffic_together.py:concurrency"
```

[`ConcurrencyMiddleware`][paceapi.integrations.starlette.ConcurrencyMiddleware] caps in-flight HTTP requests across the whole app (releasing after the last response byte). Its `key=` receives the `HTTPConnection` (e.g., `client_ip` or `RequestHeader`). WebSockets pass through untouched.

## Scope and limitations

- **Process-local:** With 4 workers, a limit of 10 permits up to 40 in-flight requests total—size limits per worker.
- **Generators and WebSockets:** `@limit.held()` rejects async-generator endpoints and WebSockets at decoration time (return `StreamingResponse` to stream under a concurrency limit).
- **Observability:** Rejections are not sent to observers; inspect `limit.in_flight` for current usage.

## Testing and standalone usage

- Disable in tests with `with limit.disabled():` or `ConcurrencyLimit(10, enabled=False)`.
- Acquire manually outside HTTP routes with `place = await limit.take()` (returns `None` when saturated) and `place.release()` (see [`ConcurrencyLimit`][paceapi.traffic.concurrency.ConcurrencyLimit]).
