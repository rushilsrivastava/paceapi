# Keys

A limit counts requests for *someone*. The key decides who. It is a function
that looks at a request and returns a string naming the caller, such as
`"ip:203.0.113.7"` or `"user:42"`. Requests with the same key share one
allowance on a route. To share one across routes, give the limit a
[`scope`](several-limits.md#each-route-counts-on-its-own-unless-you-give-the-limit-a-scope).

## The caller's address

With no `key`, a limit uses [`client_ip`][paceapi.keys.client_ip]: the address
that connected to your server. That is the real caller only when nothing sits
between the two.

## Behind a proxy or load balancer

Behind a proxy every connection comes from the proxy, so every caller would
share one allowance. The proxy passes the caller's address on in the
`X-Forwarded-For` header. Anyone can send that header, though, and a limiter
that believed it would let a caller choose a new identity for every request.

So [`ClientIP`][paceapi.keys.ClientIP] ignores the header unless the connection
comes from an address you have named as your own proxy:

```python
--8<-- "examples/per_ip.py:key"
```

```python
--8<-- "examples/per_ip.py:route"
```

The header is read from right to left, skipping your proxies. The first address
that is not yours is the caller. Anything further left is only what the caller
claimed.

So name your proxies and nothing else. A range that also holds an address a
caller can use, the whole of a private network for one, makes that caller a
proxy: its own address is skipped like any other proxy's, and the address
before it in the header, which it wrote itself, is taken for the caller.

!!! warning "If your server rewrites the address itself"

    Some servers replace the connection's address with the forwarded one before
    your app sees it. uvicorn does this for the proxies listed in
    `--forwarded-allow-ips`, which is `127.0.0.1` unless you change it. The
    address is then already the caller's, and plain `client_ip` is enough.

    List your proxies' addresses there. With `*`, uvicorn believes any
    connection and takes the first address in the header. That is safe only
    if nothing can reach the app except through the proxy, and the proxy
    *replaces* the header with the address it saw. A proxy that adds its own
    entry to the end, as most do, leaves whatever the caller wrote in first
    place, and `*` then counts every request as whoever its caller says it is.

### When you cannot name the proxy

On some platforms the proxy in front of your app has no address you can list:
it changes, or it is any machine in a range that other customers share.
`ClientIP` has no way to say "whatever is nearest is mine", and trusting every
address makes every caller a proxy, which puts them all in one count.

What works there is the header the platform sets itself, where it has one
and removes it from what the caller sent: Cloudflare's `CF-Connecting-IP` or
Fly's `Fly-Client-IP`, say, with
[`RequestHeader`][paceapi.keys.RequestHeader]. Two things to know. It is
trustworthy only while nothing reaches the app except through the platform.
And a header's value is taken as it is written: IPv6 callers are not grouped
by network as `ClientIP` groups them, so one subscriber can be a great many
callers.

## Over a Unix socket

When a proxy talks to your app through a socket file, the server has no address
for the other end, and `client_ip` cannot name anyone. A limit keyed on it
fails each request and says why.

Tell `ClientIP` that the socket is your proxy, with
`key=ClientIP(trust_unix_socket=True)`. The caller is then read from
`X-Forwarded-For`, as it is behind any proxy you trust. If there are more
proxies in front of that one, name them in `trusted_proxies` as well.

Only a process on the same machine can connect to a socket file, and every
process that can is believed. So this is safe to say when two things hold:

- Nothing but your proxy can open the socket. Its file permissions decide
  that. Anything else on the machine that can open it can say who it is
  counted as.
- The proxy adds the address it saw to `X-Forwarded-For`, as nginx does with
  `$proxy_add_x_forwarded_for`. A proxy that passes the header on as the
  caller wrote it lets the caller choose the address, and with it the
  bucket.

## IPv6 callers

An IPv6 subscriber usually controls a whole `/64`, which is more addresses than
a limiter could ever count. Callers on IPv6 are therefore grouped by their
`/64`. `ClientIP(ipv6_prefix=56)` groups more widely, and `ipv6_prefix=128`
counts exact addresses.

## A request header

[`RequestHeader("X-Tenant")`][paceapi.keys.RequestHeader] names the caller by
the value of a header. The store holds a digest of the value, never the value
itself, so nothing sensitive ends up in the store or in logs.

!!! warning "Only for values the caller cannot choose"

    A key is only as good as the caller's inability to change it. If a header
    can hold anything, every new value is a new caller with a fresh allowance.
    That includes an API key header on a route that does not check the key
    first: someone guessing keys would never be limited.

    Use `RequestHeader` for a header your own gateway sets, such as one that
    carries the tenant. For credentials, key on what your authentication found,
    as [Limiting by user](by-user.md) does.

## A function of your own

A key can be any function that returns a string. In FastAPI it is resolved as a
dependency, which means it can use the signed-in user.
[Limiting by user](by-user.md) shows how.

Write keys with `async def` unless they do blocking work. FastAPI runs a
dependency written with a plain `def` on a worker thread, which costs more than
a small function is worth. The built-in keys are `async` for the same reason,
so a key of your own that uses one awaits it: `await client_ip(request)`.

In a Starlette app without FastAPI, a key is called with the request and
nothing else. [`authenticated_user`][paceapi.keys.authenticated_user] is a
ready-made one for Starlette's own authentication.
[Without FastAPI](starlette.md#keys) says more.

## When a key has no answer

A key may return `None`, or an empty string, meaning it cannot tell who the
caller is. `RequestHeader("X-Tenant")` does when the header is missing, and
`client_ip` does over a Unix socket.

By default the request then fails with
[`MissingKeyError`][paceapi.errors.MissingKeyError], which reaches the caller as
a 500 and names the route in your logs. This is loud on purpose. A key that
quietly named nobody would switch the limit off, or put every such caller in
one shared bucket, and you would find out during an incident.

There are two ways to say what you want instead:

- **Fall back to another key.** `first_of(user_key, client_ip)` counts a
  signed-in caller by account and anyone else by address.
  [Limiting by user](by-user.md#signed-in-callers-and-everyone-else) shows it.
- **Say the limit does not apply.**
  `limiter.limit("5/minute", key=..., on_missing_key="skip")` lets such
  requests through without counting them.
