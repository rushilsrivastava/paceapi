# Meters, failure counting, and WebSockets

Standard limits charge `1` unit before the endpoint runs. Three APIs handle cases where that model doesn't fit: post-execution meters, failure-only limits, and WebSocket message limits.

## Post-execution meters

[`limiter.meter(...)`][paceapi.ratelimit.limiter.Limiter.meter] accepts the same rates, `key`, and `scope` arguments as `limit()`, and injects a [`Meter`][paceapi.ratelimit.meter.Meter]. On entry it performs a zero-cost check (returning 429 if the caller is already exhausted), and your handler charges the actual cost once known:

```python
--8<-- "examples/token_budget.py:route"
```

- `await meter.charge(n)` records `n` units unconditionally (forced charge), allowing callers to go slightly into debt on their final or concurrent requests.
- `await meter.hit(n)` records `n` units only if they fit, returning a `Decision`.
- Response headers reflect the balance checked on entry.
- Requests that fail before calling `charge()` consume nothing.

Use [`TokenBucket`][paceapi.ratelimit.algorithms.TokenBucket] for post-execution budgets so debt is repaid at the refill rate rather than reset at the next window boundary:

```python
--8<-- "examples/token_budget.py:limiter"
```

Key budgets on verified identities—never on unvalidated headers:

```python
--8<-- "examples/token_budget.py:key"
```

With `on_missing_key="skip"`, a caller whose key returns `None` gets a meter that counts nothing:

```python
--8<-- "tests/examples/test_rate_limit_options.py:meter-skip"
```

Outside HTTP handlers, instantiate a meter directly: `Meter(limiter, "user:42", "100000/day", scope="batch")`.

For example, in a nightly job:

```python
--8<-- "tests/examples/test_rate_limit_options.py:meter-direct"
```

For streaming responses and client-disconnect handling, see the [LLM token budget recipe](../../recipes/token-budget.md).

## Counting only failures

Pass `count="failures"` to check the limit on entry (cost 0) and charge only when the request fails:

```python
--8<-- "examples/login_attempts.py:route"
```

Because failures are only charged after execution, concurrent requests are all admitted before any failure is recorded. Pair a failure limit with a normal request-rate limit (with a distinct rate or `scope`) to cap concurrency bursts.

Failure classification:

- Default: HTTP status ≥ 400 except `429`.
- `failures={401, 403}`: restricts counting to specific status codes (recommended for app-wide limits so `404`s aren't counted). App-wide failure limits also need `scope=`; otherwise each route keeps its own failure count.
- Unhandled exceptions count as `500`.
- Cancelled requests and client disconnects are not counted.

### FastAPI dependency visibility

FastAPI dependencies only observe exceptions propagating through them, not returned response objects:

- Raise `HTTPException(401)` rather than returning `JSONResponse(status_code=401)`.
- Place the failure limit **before** any dependencies whose exceptions it should count.
- Non-HTTP exceptions count as `500` even if a custom exception handler converts them to another status. If your app raises its own exception types, charge a [meter](#post-execution-meters) in the endpoint instead (see [Login throttling](../../recipes/login.md#apps-with-custom-exceptions)).
- On FastAPI 0.118+, validation errors (`422`) and post-response errors (streaming/background task exceptions as `500`) also propagate through dependencies—specify explicit `failures={...}` to exclude them.
- On WebSockets, unhandled exceptions count as `500`; normal disconnects count as nothing.

Starlette's [`RateLimitMiddleware` and `@limited`](starlette.md#counting-only-failures) inspect the actual HTTP response status directly and count both raised and returned error responses.

For full trade-offs on key selection and credential-stuffing protection, see the [Login throttle recipe](../../recipes/login.md).

## WebSockets

Attach `limiter.limit(...)` to a WebSocket route to limit connections at handshake time, and inject `limiter.meter(...)` to limit messages with `await meter.hit()` inside the receive loop:

```python
--8<-- "examples/websocket_messages.py:route"
```

When `decision.allowed` is `False`, send a warning, drop the message, or close the socket (e.g., code `1008`). Give the meter a distinct `scope` if it uses the same rate as the connection limit so they do not share a bucket.

See the [WebSocket limits recipe](../../recipes/websockets.md) for connection/key caveats.
