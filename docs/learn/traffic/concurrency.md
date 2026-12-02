# Concurrency limits

A rate limit says how often. A concurrency limit says how many at the same
moment, which is what protects something with only so much room: a pool of
database connections, a slow service behind your app, the memory of the
process. Ten reports a minute is a rate. Ten reports at once is this.

## A limit, and a route that holds a place

```python
--8<-- "examples/concurrency_limit.py:imports"
```

```python
--8<-- "examples/concurrency_limit.py:limits"
```

```python
--8<-- "examples/concurrency_limit.py:held"
```

`held()` goes on the endpoint itself, under the route decorator. A place is
taken before the endpoint is called, and let go when the work is over. The
whole app is in
[`examples/concurrency_limit.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/concurrency_limit.py).

**A place is taken after the route's dependencies have run.** That is why a
request that fails authentication takes none. It also means that what a
dependency opens is not bounded by the limit: thirty requests at once for a
route that takes a database session from `Depends` open thirty sessions,
though only ten of them go on to the endpoint. Where the thing to protect is
opened by a dependency, open it inside the endpoint instead, or use
[the middleware](#for-the-whole-app), which takes its place before the app
is reached at all.

## A request there is no place for

It is answered 503, with a `Retry-After` header and a JSON body:

```json
{"detail": "Too many requests in flight. Try again in 1 second."}
```

`retry_after=` on the limit is how long the caller is told to wait, one second
unless you say. The error is a
[`ConcurrencyLimitExceeded`][paceapi.traffic.exceeded.ConcurrencyLimitExceeded],
which is an `HTTPException`: an exception handler of your own can answer it
another way.

## Waiting for a place

With `wait=`, a request that finds every place held waits that many seconds
for one before it is turned away. Whoever waits is given the next place that
is let go, in the order they came, and a request that arrives cannot go ahead
of those who wait. A request that is cancelled while it waits leaves the line
at once. Not every server cancels a request when its caller goes: where it
does not, the request waits until it is given a place or `wait=` runs out.

Keep the wait short. A request that waits is still a request in flight, with
its connection open and whatever its route's dependencies opened still held.

## Places for each caller

One caller should not be able to hold every place. With `key=`, each caller
has places of their own, as the export above does: two exports at once for
each user, however many users there are.

The key is the name of an argument of the endpoint, or a function of some of
them, giving text or a whole number. A request it gives `None` for is about
nobody, and fails with
[`MissingKeyError`][paceapi.errors.MissingKeyError], so that a key which names
nobody cannot switch the limit off unnoticed. `on_missing_key="skip"` lets
such a request by, with no place taken.

Nothing is remembered of a caller who holds no place and waits for none, so
there is no number of callers that is too many.

## When a place is let go

- **An endpoint that returns a value**, which FastAPI makes a response of:
  when the endpoint returns.
- **An endpoint that returns a response**: when the response has been sent.
  That is the last piece of a streamed one, the background task that goes
  with it, or the moment the client goes away.
- **A request that is cancelled, or whose response is never sent**: no later
  than the end of the request. A place is never lost.

A request that is answered without the endpoint being called takes no place:
one answered by
[`@ns.response`][paceapi.cache.namespace.Namespace.response] with what it
kept, for one. That takes `@ns.response` written above `@held()`. The other
way round, a place is taken before the cache is looked in, and a request the
cache could have answered is turned away when every place is held.

## For the whole app

```python
--8<-- "examples/traffic_together.py:concurrency"
```

`busy` is a limit like those above, `ConcurrencyLimit(50, wait=0.5)` say, and
the middleware is imported from `paceapi.integrations.starlette`.
[`ConcurrencyMiddleware`][paceapi.integrations.starlette.ConcurrencyMiddleware]
takes a place before the app is reached and lets it go when the app is done
with the request, after the last byte of its response. Its `key=` is a key as
a rate limit's is, called with the connection alone: `client_ip`, or a
`RequestHeader`. WebSockets pass straight through.

The 503 the middleware answers with is made by the middleware, outside the
app: an exception handler of your own is not called for it, as it is for the
decorator's.

## What it is not

- **It is one process's own.** With four worker processes, a limit of ten
  allows forty. Divide what the thing behind can bear by the number of
  workers.
- **It is not for an endpoint that yields its response**, or for a WebSocket
  endpoint. Both are refused when they are decorated. Return a
  `StreamingResponse` to stream under a limit.
- **Nobody is told.** A request that is turned away is not passed to an
  observer. Read `limit.in_flight` to see how many places are held.

## In tests, and outside a request

`with reports.disabled():` switches a limit off for a block, for the tests
that are not about it, and `ConcurrencyLimit(10, enabled=False)` makes one that
is off from the start.

Outside a request, `await limit.take()` gives a place, or `None` when there is
none, and `place.release()` lets it go. See
[`ConcurrencyLimit`][paceapi.traffic.concurrency.ConcurrencyLimit].
