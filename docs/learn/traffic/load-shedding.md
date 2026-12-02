# Load shedding

When a process has more to do than it can, every request gets slower, and the
ones that matter most wait behind the ones that matter least. Load shedding
turns some away at once, with a 503 that costs nothing to make, so that the
rest are still answered.

## Who is turned away first

```python
--8<-- "examples/load_shedding.py:shedder"
```

A [`LoadShedder`][paceapi.traffic.shed.LoadShedder] names the classes of
request that can be turned away, and for each the share of load at which it
is. A class that is not named is never turned away by it, so the requests
that matter most are the ones you do not mention.

What class a request is comes from a key, called with the connection alone:

```python
--8<-- "examples/load_shedding.py:priority"
```

It is read from the request, before the app is reached: a header, an API key
looked up in memory, the user that authentication middleware put on the
connection. It cannot be a FastAPI dependency, because by the time one of
those has run, the work that shedding was to save has been done. A request the
key gives `None` for, or a name that was not given a share, is never turned
away.

The whole app is in
[`examples/load_shedding.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/load_shedding.py).

## What load is

Load is one number, and `1.0` is all the process can do. It is the greater of
two measures:

- **Requests in flight**, as a share of `in_flight=`. Everything
  [`LoadSheddingMiddleware`][paceapi.integrations.starlette.LoadSheddingMiddleware]
  has let in and that the app is not yet done with.
- **How late the event loop is running**, as a share of `lag=`. A timer is
  set a tenth of a second ahead, and how late it runs is how long something
  held the loop. It catches what a count cannot: a few requests that are
  each doing too much.

Give either or both. `shedder.load` reads the number, and `shedder.in_flight`
the count.

The lag is measured only while requests are coming. An app that nobody calls
has no timer running, and the first request after a quiet spell starts one.

## A request that is turned away

It is answered 503, with `Retry-After` and a JSON body, before the app has
done anything for it:

```json
{"detail": "The server is busy. Try again in 1 second."}
```

`retry_after=` on the shedder is how long it is told to wait. The response is
made by the middleware, so the app's own exception handlers do not see it.

## Choosing the numbers

Start from what the process can do, not from what it usually does. If it
stays healthy with 200 requests in flight, `in_flight=200` and a share of
`0.5` turn the least important class away at 100: half of the room is kept
for everyone else.

A lag of a quarter of a second is a loop in trouble. On a healthy one it is a
few milliseconds.

## What it is not

- **It is one process's own.** Each worker counts its own requests and
  measures its own loop, which is right: load is a fact about one process.
- **It is not a concurrency limit.** A
  [concurrency limit](concurrency.md) protects one thing with only so much
  room, and treats every request alike. This protects the process, and
  chooses.
- **It has no form for one route.** A request has to be turned away before
  any work is done for it, and that is before a route is chosen.
- **Nobody is told.** A request that is turned away is not passed to an
  observer.

## In tests

`with shedder.disabled():` switches it off for a block, and
`LoadShedder(..., enabled=False)` makes one that is off from the start.
