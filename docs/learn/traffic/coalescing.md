# Request coalescing

When many concurrent requests arrive for the same uncached resource at the same time, [`CoalescingMiddleware`][paceapi.integrations.starlette.CoalescingMiddleware] executes the app once and broadcasts the response to all waiting callers.

```python
--8<-- "examples/coalescing.py:imports"
```

```python
--8<-- "examples/coalescing.py:coalescing"
```

Coalescing does not retain responses after completion—subsequent requests execute normally. Combine with `ResponseCacheMiddleware` to both coalesce stampedes and cache results (see [Middleware order](together.md#with-a-response-cache)).

Full example: [`examples/coalescing.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/coalescing.py).

## Request matching rules

Two requests coalesce only when both are `GET` requests (without a body) matching on:

- Scheme, host, path, query string, and `Origin` header
- **`credentials=`** headers (`Authorization`, `Cookie` by default) so authenticated callers only coalesce with their own concurrent requests
- **`vary=`** headers (e.g., `Accept-Language`)
- Conditional and range headers (`If-None-Match`, `If-Modified-Since`, `Range`)

If your app identifies callers by another header (e.g., `X-API-Key` or `X-Forwarded-For`), pass the complete list in `credentials=` (replaces the default). Routes that vary on non-header identity (client TLS certificates or peer IP) should not be coalesced.

```python
--8<-- "tests/examples/test_traffic_options.py:coalescing-credentials"
```

Pass every option to a single `CoalescingMiddleware`. Added twice, the outer instance runs first with its own settings, so one without your `credentials=` could share a response before the other sees the request.

List request headers that change the response in `vary=`, so requests that differ in them are not coalesced:

```python
--8<-- "tests/examples/test_traffic_options.py:coalescing-vary"
```

A `GET` that announces a body (`Content-Length` or `Transfer-Encoding`) always reaches the app. A body sent with neither header, which HTTP/2 allows, is not detected: do not coalesce `GET` routes whose response depends on the request body.

If the downstream response includes its own `Vary` header, it is only shared with waiters whose matching request headers equal the leader's.

## Which responses are shared

Only cacheable responses with a known `Content-Length` ≤ `max_body` (1 MiB default) are shared:

- 2xx success (excluding partial responses)
- No `Set-Cookie`
- No `Cache-Control: no-store` or `no-cache`
- No `Cache-Control: private` unless the request carried credentials

Set the size limit in bytes with `max_body=`:

```python
--8<-- "tests/examples/test_traffic_options.py:coalescing-max-body"
```

Streaming responses (no `Content-Length`) pass through unshared. If the leader's response is unshareable, fails, or is cancelled before completion, all waiters immediately execute against the app themselves.

With no waiters present, the leader's response streams out normally; when waiters attach, the leader's body is buffered until complete so a slow leader reader does not block waiters.

## Trade-offs

- **Waiters do not run the app:** Route dependencies and route-level rate limits run only for the leader. Place rate limits that must count every caller *outside* `CoalescingMiddleware`.
- **Read-your-writes:** A waiter can receive data read by a leader that started before an intervening write. Requests with `Cache-Control: no-cache` or `no-store` bypass coalescing to force a fresh read. Exclude endpoints requiring strict linearizability.
- **Shared response headers:** Per-request headers like `X-Request-ID` are copied from the leader. Rate-limit headers are stripped from follower copies since followers were not individually counted inside the middleware.
- **Uncacheable routes add wait latency:** Followers wait until the leader sends headers before discovering a response isn't shareable; exclude routes that always set cookies, `no-store`, or errors.

## Scoping to specific routes

Mount `CoalescingMiddleware` on a sub-app for routes that should coalesce (or pass `middleware=[Middleware(CoalescingMiddleware)]` on a Starlette `Route`/`Mount`).

## Scope and placement

Coalescing is **process-local**, applies to **`GET` only**, and emits no observer events or response headers. See [Middleware order](together.md) for where it sits relative to sessions, rate limits, caches, concurrency limits, deadlines, and load shedding.
