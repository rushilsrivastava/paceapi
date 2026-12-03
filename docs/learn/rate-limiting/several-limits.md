# Multiple limits, scopes, and costs

Enforce burst and sustained rates together, share quotas across routes, and assign non-uniform costs per request.

## Multiple rates on one limit

Pass multiple rates to `limit()` to enforce all of them atomically:

```python
--8<-- "examples/several_limits.py:rates"
```

If any rate would be exceeded, none of the rates are incremented and `Retry-After` reflects the longest wait.

Full example: [`examples/several_limits.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/several_limits.py).

## Router and app-level limits

Because `limiter.limit(...)` returns a FastAPI dependency, it works on individual routes, `APIRouter`, `include_router()`, and `FastAPI(dependencies=[...])`:

```python
--8<-- "examples/several_limits.py:router"
```

## Route scopes vs. shared scopes

By default, each route has its own bucket identified by HTTP method and declared route template (including router prefixes). `/items/1` and `/items/2` share a bucket; `GET /items` and `POST /items` do not.

Attach a `"10/minute"` limit to a router without a `scope=` and each route on that router gets 10/minute independently. Pass `scope=` to share a single quota across multiple routes:

```python
--8<-- "examples/tenant_quota.py:quota"
```

Outside a route, [`limiter.hit()`][paceapi.ratelimit.limiter.Limiter.hit] takes `scope=` directly, and each scope keeps its own count for a key:

```python
--8<-- "tests/examples/test_rate_limit_options.py:hit-scope"
```

## Combining multiple `limit()` dependencies

When a request passes through multiple separate limits (app, router, and route), they execute in outer-to-inner order:

- Each `limit()` call is atomic across its own rates, but separate `limit()` calls are independent: if an earlier limit succeeds and a later one returns 429, the earlier limit's count remains incremented. Put rates that must succeed or fail together in one `limit()` call.
- Avoid attaching two `limit()` calls with the same rate and scope to the same route—both will increment the same bucket.
- Response headers reflect the tightest remaining quota among all applied limits.

## Request costs

By default each request costs `1` unit. Override `cost=` with a fixed integer or a FastAPI dependency.

### Fixed costs on a shared scope

Fixed costs are useful when routes share a `scope` with different weights (on an isolated route, `"60/minute"` at `cost=10` is identical to `"6/minute"`):

```python
--8<-- "examples/several_limits.py:cost"
```

To apply one router-level limit with per-route weights without double-counting, pass a cost dependency that inspects `request.scope["route"]`:

```python
--8<-- "examples/several_limits.py:by-route"
```

```python
--8<-- "examples/several_limits.py:by-route-router"
```

### Dynamic costs from the request

Use a dependency to compute cost from request parameters or payloads before the endpoint runs:

```python
--8<-- "examples/several_limits.py:batch"
```

```python
--8<-- "examples/several_limits.py:dynamic"
```

If a batch's cost exceeds the remaining quota, it returns 429 without decrementing the bucket, allowing smaller requests to proceed. Keep the maximum validated cost ≤ the rate's limit—a cost larger than the full limit can never succeed and always returns 429.

Outside a route, pass `cost=` to `limiter.hit()` yourself:

```python
--8<-- "tests/examples/test_rate_limit_options.py:hit-cost"
```

### Post-execution costs

When the cost is only known after execution (such as LLM tokens or query rows), use [`limiter.meter()`](counting.md#post-execution-meters).

Outside a route, `limiter.hit(..., force=True)` counts such a cost even when it does not fit:

```python
--8<-- "tests/examples/test_rate_limit_options.py:hit-force"
```
