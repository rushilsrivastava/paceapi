# Failure modes

A rate limiter stands in front of every request. What it does when its store
is slow or down matters more than it does for most code, because the store's
trouble can become your whole API's trouble. This page is about what paceapi
does then, and the four settings that change it.

None of this applies to the in-memory store, which has nothing to wait for.

## What happens with no settings at all

- **A slow store is given up on.** A call to the store gets one second. redis-py
  on its own would wait for as long as the server took.
- **A request the store could not count is let through.** This is called
  failing open. It is the default because a rate limiter that takes your API
  down with it is worse than one that is briefly absent.
- **A store that just failed is left alone for a second.** Requests in that
  second do not wait on it at all. Then one request tries it, while the others
  keep going past, so a server that is still down is asked once and not by
  everyone.

The result is that a Redis outage costs your API one short wait, not one for
every request.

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

`on_store_error="raise"` raises the store's own error, for code that wants to
decide for itself. In a route that is a 500 unless you handle it.

## The settings

| Setting | Default | What it does |
|---|---|---|
| `store_timeout` | `1.0` | Seconds one call to the store may take. `None` waits. |
| `store_cooldown` | `1.0` | Seconds a failed store is left alone. `None` tries it every time. |
| `fallback` | none | A second store to count in while the first is failing. |
| `on_store_error` | `"allow"` | What to do when nothing could count: `"allow"`, `"deny"` or `"raise"`. |

Set `store_timeout` a little above what your store normally takes at its
slowest. A quarter of a second is generous for a Redis in the same network.

## Knowing that it happened

A failure is logged as an error on the `paceapi` logger, with the store's
exception, at most once a minute for as long as the trouble lasts. A recovery
is logged once the store has stayed up for a minute.

[Observers](../../reference.md#observing) are told about every failure as it
happens, through `on_store_error`. The event carries the error and what was
done about it: `"allow"`, `"deny"`, `"raise"`, or `"fallback"` when the request
was counted in the fallback store. A request that skips a store which is being
left alone is not a new failure, and raises no event.
