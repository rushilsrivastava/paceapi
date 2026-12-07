# Keys

A key function maps a request to a caller identifier string (for example `"ip:203.0.113.7"` or `"user:42"`). Requests sharing a key share the same quota on a route. Pass `scope=` to share one quota across routes (see [Route scopes vs. shared scopes](several-limits.md#route-scopes-vs-shared-scopes)).

## Client IP

By default, limits use [`client_ip`][paceapi.keys.client_ip], which reads the peer IP of the TCP connection. This is only accurate when clients connect directly to your server.

## Behind a proxy or load balancer

Behind a reverse proxy, every TCP connection comes from the proxy's IP. Trusting `X-Forwarded-For` blindly is unsafe because clients can forge it to bypass limits.

Use [`ClientIP`][paceapi.keys.ClientIP] with `trusted_proxies` to specify your proxy IPs or CIDRs:

```python
--8<-- "examples/per_ip.py:key"
```

```python
--8<-- "examples/per_ip.py:route"
```

`ClientIP` parses `X-Forwarded-For` right-to-left, stripping trusted proxy addresses and returning the first untrusted IP. Any entries further left are ignored as client-supplied.

Only list actual proxy addresses—never an entire private subnet that untrusted callers can originate from.

!!! warning "Servers that rewrite client IPs"

    If your ASGI server already rewrites the connection address (for example `uvicorn --forwarded-allow-ips`), plain `client_ip` is sufficient. List specific proxy IPs in `--forwarded-allow-ips`. `*` is only safe when the app is unreachable outside your proxy **and** the proxy overwrites `X-Forwarded-For`: with `*`, uvicorn takes the leftmost entry, which an appending proxy leaves client-controlled.

### Proxies without a stable address

On platforms where the proxy's address is unknown or shared with other tenants, `trusted_proxies` cannot name it, and trusting every address collapses all callers into one bucket. Use the platform's own client-IP header instead (for example Cloudflare's `CF-Connecting-IP` or Fly's `Fly-Client-IP`) via [`RequestHeader`](#request-headers):

- Only trust it when the app is unreachable except through the platform, which must strip the header from client requests.
- Header values are used verbatim, so IPv6 callers are not grouped by `/64` as they are with `ClientIP`.

## Unix sockets

Connections over a Unix domain socket have no peer IP, so `client_ip` returns `None` and triggers `MissingKeyError`.

Set `key=ClientIP(trust_unix_socket=True)` to treat the local proxy on the socket as trusted and read the client IP from `X-Forwarded-For` (adding `trusted_proxies` for any upstream proxies in front of it).

```python
--8<-- "tests/examples/test_rate_limit_options.py:unix-socket"
```

Only enable `trust_unix_socket=True` when:

- Socket file permissions restrict access exclusively to your proxy.
- The proxy appends the real client IP to `X-Forwarded-For` (e.g., nginx `$proxy_add_x_forwarded_for`) rather than forwarding an untrusted header verbatim.

## IPv6 grouping

Because IPv6 clients typically control an entire `/64` prefix, `client_ip` and `ClientIP` group IPv6 addresses by `/64` by default. Adjust with `ClientIP(ipv6_prefix=56)` or `ipv6_prefix=128` for exact addresses.

```python
--8<-- "tests/examples/test_rate_limit_options.py:ipv6-prefix"
```

## Request headers

[`RequestHeader("X-Tenant")`][paceapi.keys.RequestHeader] keys on a request header value. Values are hashed before storage or logging so sensitive headers are never stored in plain text.

!!! warning "Only key on gateway-controlled headers"

    Never key on a header that unauthenticated callers can invent (including unverified API key headers), or attackers can bypass limits by rotating values. Use `RequestHeader` for headers injected by a trusted gateway; for credentials, key on the authenticated identity instead (see [Limiting by user](by-user.md)).

## Custom key functions

In FastAPI, any function (or dependency) returning `str | None` works as a key—see [Limiting by user](by-user.md).

Prefer `async def` for lightweight keys: FastAPI runs plain `def` dependencies in a thread pool. Built-in keys are `async`, so call them with `await client_ip(request)`.

In plain Starlette, keys receive only the `HTTPConnection` / `Request`. A key that cannot be called that way is rejected when the app is built: one that relies on FastAPI injection, and one with a parameter annotation that cannot be read at runtime. On the first parameter, an annotation whose text is `Request`, `HTTPConnection` or `WebSocket` is accepted unread, as when the name is imported under `TYPE_CHECKING`. [`authenticated_user`][paceapi.keys.authenticated_user] integrates with Starlette's `AuthenticationMiddleware` (see [Starlette](starlette.md#keys)).

## Missing keys

A key may return `None` or `""` when it cannot identify the caller (e.g., a missing header or a Unix socket without `trust_unix_socket=True`).

By default, `paceapi` raises [`MissingKeyError`][paceapi.errors.MissingKeyError] (HTTP 500) so misconfigured keys fail loudly instead of silently disabling limits or merging unrelated callers into one bucket.

To handle missing keys explicitly:

- **Fallback key:** `first_of(user_key, client_ip)` uses the first key that returns a value (see [Limiting by user](by-user.md#signed-in-and-anonymous-callers)).
- **Skip the limit:** `limiter.limit("5/minute", key=..., on_missing_key="skip")` bypasses the limit when the key returns `None` or `""`.

For example, with a key read from a header that only a gateway sets:

```python
--8<-- "tests/examples/test_rate_limit_options.py:limit-skip"
```
