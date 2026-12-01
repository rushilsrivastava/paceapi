# Keys

A limit counts requests for *someone*. The key decides who. It is a function
that looks at a request and returns a string naming the caller, such as
`"ip:203.0.113.7"` or `"user:42"`. Requests with the same key share one
allowance.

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

!!! tip "If your server already rewrites the address"

    Some servers can do this themselves: uvicorn does when started with
    `--forwarded-allow-ips`. The connection's address is then already the
    caller's, and plain `client_ip` is enough. Do one or the other, not both.

## IPv6 callers

An IPv6 subscriber usually controls a whole `/64`, which is more addresses than
a limiter could ever count. Callers on IPv6 are therefore grouped by their
`/64`. `ClientIP(ipv6_prefix=56)` groups more widely, and `ipv6_prefix=128`
counts exact addresses.

## A request header

[`header("X-API-Key")`][paceapi.keys.header] names the caller by the value of a
header. The store holds a digest of the value, never the value, so credentials
do not end up in the store or in logs.

Use it only for values a caller cannot make up. If any value is accepted, each
new one gets a fresh allowance.

## A function of your own

A key can be any function that returns a string. In FastAPI it is resolved as a
dependency, which means it can use the signed-in user.
[Limiting by user](by-user.md) shows how.

## When a key has no answer

A key may return `None`, meaning it cannot tell who the caller is.
`header("X-API-Key")` does when the header is missing, and `client_ip` does
when the server has no address for the peer, as over a Unix socket.

By default the request then fails with
[`MissingKeyError`][paceapi.errors.MissingKeyError], which reaches the caller as
a 500 and names the route in your logs. This is loud on purpose. A key that
quietly named nobody would switch the limit off, and you would find out during
an incident.

There are two ways to say what you want instead:

- **Fall back to another key.** `first_of(header("X-API-Key"), client_ip)`
  counts by the header when it is there and by address when it is not.
- **Say the limit does not apply.**
  `limiter.limit("5/minute", key=..., on_missing_key="skip")` lets such
  requests through without counting them.
