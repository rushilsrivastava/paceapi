# Putting them together

Each of the four does one thing. An app under real load wants several, and
then the order they are in decides what each one sees.

```python
--8<-- "examples/traffic_together.py:imports"
```

```python
--8<-- "examples/traffic_together.py:parts"
```

```python
--8<-- "examples/traffic_together.py:order"
```

Starlette puts the middleware added last on the outside, so the list reads
from the app outwards. A request meets them from the bottom up. The whole app
is in
[`examples/traffic_together.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/traffic_together.py),
and each claim below is a test of it.

## Why this order

**Shedding is first.** A request that is turned away should cost nothing, and
should not be held against its caller: it is not counted by the rate limit
further in, because it was the server that could not take it. And the
shedder's count of what is in flight is then a count of everything, the
requests that are waiting further in included.

Only two things go outside it. Authentication middleware, if `priority` reads
the signed-in user: inside, every caller looks anonymous, and the wrong class
is turned away. And CORS middleware, which has to see every response for a
browser to be shown it, a 503 included.

**The deadline is outside whatever a request can wait in.** A request can
wait for a place, for a rate limit's store, or for another request's
response. With the deadline outside all three, that time is part of what it
has. A request that waits for a place for longer than the deadline is
answered 504 when its time is up, and leaves the line.

**A limit that is to count every request is outside whatever answers without
the app.** Coalescing answers a waiting request with another's response, and
a response cache answers with what it kept. A rate limit inside either counts
only the requests that got through. Outside, it counts them all.

**Coalescing is outside the concurrency limit.** A request that is answered
by another's response never takes a place. Five requests for one report need
one place, not five.

**Sessions go inside coalescing**, with anything else that sets a cookie on a
response as it goes out. Coalescing shares nothing that sets a cookie, and it
can only see a cookie that is set inside it.

**The concurrency limit is nearest the app**, because what it protects is
there.

## A route that must always be answered

A load balancer asks each instance whether it is well, and stops sending
requests to one that says no. Told 503 because every place is held, or 429
because it asks from one address more often than the rate allows, it takes
the instance out just when the others need it most. With the order above and
nothing more, that is what a health check is told.

Each of the three that turn requests away has a way to let one by. The
shedder never sheds a request of no class. A concurrency limit and a rate
limit take a key, and with `on_missing_key="skip"` let by whatever the key
names nobody for:

```python
--8<-- "examples/traffic_health_check.py:keys"
```

```python
--8<-- "examples/traffic_health_check.py:order"
```

The deadline and coalescing have no such way out, and a health check needs
none: it is answered at once, and one answer serves two that ask together.
The whole app is in
[`examples/traffic_health_check.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/traffic_health_check.py).

## With a response cache

[`ResponseCacheMiddleware`](../caching/responses.md#in-front-of-the-whole-app)
goes just inside coalescing. A hundred requests for a response that has just
run out then become one read of the cache, one call to the app and one write,
which the hundred are all sent. The other way round, each of the hundred
reads the cache for itself, and each writes what it was sent.

## Limits on one route

`@limit.held()`, `@deadline.enforced()` and a rate limit that is a dependency
are part of the route, and so inside every middleware. A request that
coalescing answers never reaches them. That is the point of it, and it is
also why a route whose every request must be seen, one that is paid for by
the call, should not be coalesced.

Where one endpoint has both decorators, the one written above is the one
outside, as with any two decorators. `@deadline.enforced()` above
`@limit.held()` counts the wait for a place as part of the request's time: a
request still in line when its time is up is answered 504. The other way
round, a request waits for its place for as long as `wait=` allows, and its
deadline begins only once it has one. The first is nearly always what is
meant, and `@ns.response` goes above both, so that what is answered from the
cache takes no place and no time.

All of them go under the route decorator. Written above it they do nothing,
and nothing says so: FastAPI has already taken the endpoint as it was.

## One process

Everything on this page is one process's own: its places, its count of what
is in flight, its event loop, the requests it is answering at this moment.
Only the rate limit's count, with a shared store, is the whole app's.
