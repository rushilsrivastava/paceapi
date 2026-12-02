# Coalescing

A page takes two seconds to make, and a hundred people ask for it in the same
second. Without help the app makes it a hundred times. Coalescing makes it
once: the first request reaches the app, and the others wait for it and are
sent the same response.

```python
--8<-- "examples/coalescing.py:imports"
```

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
scheme, host, path and query, come from the same `Origin`, and carry the same
values in two kinds of header:

- **`credentials=`**, the headers that say who a request is from:
  `Authorization` and `Cookie` unless you say otherwise. So one caller's
  requests are answered by one another, and never by another caller's.
- **`vary=`**, any other request headers your responses depend on:
  `Accept-Language`, for an app that answers in the reader's language.

**It knows a caller only by those headers.** If your app tells callers apart
by anything else, an `X-API-Key` header for one, or the `X-Forwarded-For` a
proxy sets, give `credentials` the whole list, that header and the two: what
you give takes the place of the default. A caller told apart by what is in no
header, a client certificate or the address of the connection itself, is not
seen here. Keep such routes out of it.

They also have to ask on the same terms. A request that says what it has
already, with `If-None-Match` or `If-Modified-Since`, may be told 304, and
one that asks for a part with `Range` is sent a part: neither is answered by
what was made for a request that asked without, nor the other way round.
Requests on the same terms are answered by one another as before.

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

The first request is not kept waiting for the others. Its response starts
when the app starts it. With nobody waiting at that moment the rest goes out
as it comes, untouched. With someone waiting, the body is kept back until it
is whole, so that the app is never held up by how fast one caller reads
while others wait on the app. If they have all gone by the time the app
sends its next piece, what was kept back goes out with it.

## What it gives up

- **A request that waits is not seen by the app.** Not by the route's
  dependencies, and not by a limit on the route, which counts the one request
  that reached it. A limit that is to count every request goes outside this.
- **It can be sent what was read before a write.** A request that waits is
  sent what the app read for the first one, which can be older than itself
  by as long as the first has been in flight. Someone who saves and at once
  reads can be answered by a read that began before the save. A request that
  says `Cache-Control: no-cache` or `no-store` always reaches the app, which
  is how a client asks to read its own write. Where every read must see
  every write before it, keep the route out.
- **What is one request's own is the first one's.** A request id that the
  app puts on its response is the same on every copy. A rate limit's headers
  are the exception: they are left off the copies, since whoever waited was
  not counted.
- **A wait can be for nothing.** Whoever waits for a response that is not
  shared has waited as long as the first took to start answering, and then
  asks for itself. That wait is the first request's, however quick its own
  answer would have been. Where no response is ever shared, a route that
  always says `no-store`, sets a cookie or fails, the wait is all this adds.
  Keep such routes out.

## Some routes and not others

The middleware has no list of paths. Give the routes that are to be
coalesced an app of their own, with this as its middleware, and mount it. On
plain Starlette, a `Route` or a `Mount` takes `middleware=` itself.

## Where it goes

What is outside this middleware sees every request. What is inside sees one
of those that asked together.

- **Sessions, and anything else that sets a cookie on the way out, go
  inside.** There this sees the cookie and shares nothing. Outside, the
  cookie is added after a copy has been made, and the second visitor is sent
  a page made for the first.
- **A limit that is to count every request goes outside.**
- **A concurrency limit goes inside**, or whoever is only waiting holds a
  place.
- **A load shedder goes outermost all the same**, as [its page](load-shedding.md)
  says: what it turns away should have cost nothing. Its count of what is in
  flight then takes in whoever is waiting here, which is a request the
  process is holding, though not one at work. Allow for them in `in_flight=`.
- **A deadline goes outside**, so that the wait counts against it.

[Putting them together](together.md) has the whole order.

## What it is not

- **It is one process's own.** Each worker coalesces what reaches it.
- **Only `GET`.** Anything else always reaches the app, and so does a `GET`
  that says it has a body. One whose body is not announced, as HTTP/2
  allows, is not told from one without.
- **Nobody is told**, and nothing on a shared response says that it was.
