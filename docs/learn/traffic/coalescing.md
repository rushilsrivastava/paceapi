# Coalescing

A page takes two seconds to make, and a hundred people ask for it in the same
second. Without help the app makes it a hundred times. Coalescing makes it
once: the first request reaches the app, and the others wait for it and are
sent the same response.

```python
--8<-- "examples/coalescing.py:coalescing"
```

Nothing is kept. Once the response is out, the next request reaches the app
again. To keep a response for a while as well, see caching: the two go
together, and [Putting them together](together.md) says in which order.

The whole app is in
[`examples/coalescing.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/coalescing.py).

## What "the same thing" is

Two requests are for the same thing when both are a `GET` for the same
scheme, host, path and query, and carry the same values in two kinds of
header:

- **`credentials=`**, the headers that say who a request is from:
  `Authorization` and `Cookie` unless you say otherwise. So one caller's
  requests are answered by one another, and never by another caller's.
- **`vary=`**, any other request headers your responses depend on:
  `Accept-Language`, for an app that answers in the reader's language.

**It knows a caller only by those headers.** If your app tells callers apart
by anything else, an `X-API-Key` header for one, give `credentials` the whole
list, that header and the two: what you give takes the place of the default.
A caller told apart by address, or by a client certificate, cannot be seen
from here at all. Keep such routes out of it.

A response that says what it depends on is believed. If it has a `Vary` of
its own, it is sent only to a waiting request that carries the same values in
the headers it names.

## What is shared, and what is not

Only a response the [response cache](../caching/responses.md) would keep is
shared:

- one that succeeded,
- that sets no cookie,
- that does not say `no-store` or `no-cache`,
- and does not say `private`, unless the request carried a credential.

It also has to say how long it is, in `Content-Length`, and be no longer than
`max_body`, a megabyte unless you say. A response that does not say is taken
for a stream, and is passed on as it comes.

Whoever is waiting for a response that turns out not to be shared asks the
app itself, at once. So does everyone when the first request fails, or is
cancelled before its response is whole.

A response is held only while someone is waiting for it. With nobody
waiting, it is passed on as it comes, and costs nothing.

## What it gives up

- **A request that waits is not seen by the app.** Not by the route's
  dependencies, and not by a limit on the route, which counts the one request
  that reached it. A limit that is to count every request goes outside this.
- **It can be sent what was read before a write.** A request that waits is
  sent what the app read for the first one, which can be older than itself
  by as long as the first has been in flight. Someone who saves and at once
  reads can be answered by a read that began before the save. Where a read
  must see every write before it, keep the route out.
- **What is one request's own is the first one's.** A request id that the
  app puts on its response is the same on every copy.
- **A failure is not shared.** Where an endpoint fails slowly, those who
  waited for the first failure then ask for themselves.

## Some routes and not others

The middleware has no list of paths. Give the routes that are to be
coalesced an app of their own, with this as its middleware, and mount it. On
plain Starlette, a `Route` or a `Mount` takes `middleware=` itself.

## What it is not

- **It is one process's own.** Each worker coalesces what reaches it.
- **Only `GET`.** Anything else always reaches the app, and so does a `GET`
  with a body.
- **Nobody is told**, and nothing on a shared response says that it was.
