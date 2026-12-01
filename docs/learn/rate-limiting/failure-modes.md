# Failure modes

A rate limiter stands in front of every request. What it does when its store
is slow or down matters more than it does for most code, because the store's
trouble can become your whole API's trouble. This page is about what paceapi
does then, and the four settings that change it.

The in-memory store has nothing to wait for and is never timed. This page is
about a store on the network.

## What happens with no settings at all

- **A slow store is given up on.** A call to the store gets one second,
  including the time to connect. redis-py on its own would wait for as long as
  the server took.
- **A request the store could not count is let through.** This is called
  failing open. It is the default because a rate limiter that takes your API
  down with it is worse than one that is briefly absent.
- **One failure only puts the store in doubt.** The next request tries it as
  usual, and while that request waits for its answer the others go past the
  store. If the store answers, nothing more comes of it. A single error costs
  the limiter one round trip.
- **A store that fails twice running is left alone for a second.** Requests in
  that second do not wait on it at all. Then one request at a time finds out
  whether it is back.

So when Redis goes down, the requests already waiting on it each wait out the
timeout, and so does the next one to arrive. After that, one request in each
pause waits and the rest are not held up at all.

A call that is given up on may still have reached Redis and been counted there.

## Too many requests at once is not a failure

A flood of requests can be more than the store can count in time. Those
requests are not treated as a store failure, because a failure lets them
through, and a flood is the thing a rate limiter exists to stop.

The Redis store lets a call wait a tenth of a second for its turn. After that
the request is answered as over the limit, with a 429.

## Keep limiting while the store is down

Failing open means no limits for as long as the outage lasts. Give the limiter
a `fallback` and it counts there in the meantime:

```python
--8<-- "examples/redis_fallback.py:limiter"
```

A memory fallback counts in each process separately. With four workers a caller
can get up to four times the limit during an outage, which is looser than
normal and far tighter than nothing.

When the first store is back, the limiter returns to it within one pause. What
the fallback counted is left to expire. If the fallback fails as well,
`on_store_error` decides.

The whole app is in
[`examples/redis_fallback.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/redis_fallback.py).

## Turn requests away instead

For an endpoint where an uncounted request is worse than a refused one, set
`on_store_error="deny"`. Requests that cannot be counted get a 429 that asks the
caller to try again in a second.

`on_store_error="raise"` raises an error, for code that wants to decide for
itself. In a route that is a 500 unless you handle it. A request that tried the
store gets the store's own error, which for a call that took too long is a
`TimeoutError`. A request that went past a store which is being left alone gets
a [`StoreUnavailableError`][paceapi.errors.StoreUnavailableError], whose cause
is what the store last failed with.

## The settings

| Setting | Default | What it does |
|---|---|---|
| `store_timeout` | `1.0` | Seconds one call to the store may take. `None` waits. |
| `store_cooldown` | `1.0` | Seconds a store that failed twice running is left alone. `None` tries it every time. |
| `fallback` | none | A second store to count in while the first is failing. |
| `on_store_error` | `"allow"` | What to do when nothing could count: `"allow"`, `"deny"` or `"raise"`. |

Set `store_timeout` a little above what your store normally takes at its
slowest. A quarter of a second is generous for a Redis in the same network.
Keep it above the tenth of a second a call may wait for its turn.

## Knowing that it happened

With `"allow"` and `"deny"`, a failure is logged as an error on the `paceapi`
logger, with the store's exception, at most once a minute for as long as the
trouble lasts. The line says what is happening to requests meanwhile, and a
fallback that fails as well gets a line of its own. A recovery is logged once
the first store has stayed up for a minute. With `"raise"` nothing is logged,
because the error is yours to handle.

[Observers](../../reference.md#observing) are told about every failure as it
happens, through `on_store_error`. The event carries the error as the store
raised it and what happened to the request: `"allow"`, `"deny"`, `"raise"`, or
`"fallback"` when it was counted in the fallback store. A request that goes
past a store which is being left alone is not a new failure, and raises no
event.
