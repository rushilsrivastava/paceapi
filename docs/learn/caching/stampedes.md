# Stampedes and stale values

A popular value runs out. A hundred requests arrive before it is made again,
and each of them makes it. This page is about making it once, and about not
making anyone wait for it at all.

## In one process, always

`get_or_set` and `@ns.cached` share one call among everyone who asks for the
same missing value at the same moment. There is nothing to turn on.

The call runs in a task of its own, so a caller who gives up does not take the
others down with it. It is cancelled when nobody is left waiting. If it raises,
nothing is kept and the error goes to everyone who waited.

## Across processes, with a lock

One process is rarely the whole app. With four workers a missing value is still
made four times, unless they agree who makes it:

```python
--8<-- "examples/cache_lock.py:lock"
```

With `lock=True` the store's lock is taken before the function is called.
Whoever does not get it waits for the value to appear, and reads it. It needs a
store every process shares, such as Redis.

A lock here is a courtesy and never a promise:

- **It lets go of itself** after the cache's `lock_ttl`, 30 seconds by default,
  in case the process that took it is gone. Set it longer than the value takes
  to make.
- **Nobody waits for ever.** After `lock_wait`, 5 seconds by default, a caller
  makes the value itself. Set it shorter than your callers are willing to wait.
- **A store that fails makes nobody wait.** The value is made as if there were
  no lock.

It costs three more calls to the store on every miss, so it is for values that
are costly to make and not for every function.

On Redis, one more number matters. Asking for a value that is not cached makes
its tokens in the store, and they are kept for `token_ttl` seconds, five minutes
by default, if nothing is written under them. A value that takes longer than
that to make finds its tokens gone and is not kept. Give
`RedisStore(client, token_ttl=...)` a time longer than the slowest thing your
cache loads.

## Without waiting at all

```python
--8<-- "examples/cache_stale.py:stale"
```

Two options return a value that is running out and make the next one behind the
request:

- **`stale=`**: for this many seconds after a value's time is up, it is still
  returned at once, and the function is called behind that request to replace
  it. One slow call is made by nobody in particular, where everyone who asked
  in the meantime would have made it.
- **`refresh_after=`**: from this age, a value that is still in its time is
  returned and replaced the same way. One in steady use never runs out, as
  long as the next is made before the old one's time is up: leave more
  between `refresh_after` and `ttl` than the function takes.

With `lock=True` as well, one process replaces the value and the others leave
it to it.

A call behind a request runs after that request has returned, with its
arguments. So the function must not use anything that ends with the request: a
database session that a dependency opened has been closed by then. Let the
function open what it needs.

If a call behind a request fails, nobody was waiting for it. It is logged and
told to the cache's observers, the old value goes on being returned for as long
as the store has it, and the call is tried again a few seconds later.

When the app shuts down, wait for the calls that are still running:

```python
--8<-- "examples/cache_stale.py:drain"
```

## Not all at the same moment

Values made together run out together. `Cache(jitter=0.1)` keeps each value
that had to be made for a little less than its time to live, at random: between
540 and 600 seconds for one made for 600. A namespace can have a jitter of its
own. A value that is `set` is kept for exactly what was said. With
`refresh_after=` a value is kept for its whole time, and the jitter is on the
age at which it is made again instead.

## Behind a tiered store

A [`TieredStore`](first-steps.md#memory-in-front-of-redis) answers from a copy
of its own, and that changes one thing here. With `stale=` or
`refresh_after=`, and `lock=True`, a value is made again once by each process
that has a copy of it, and not once among them all: after taking the lock, a
process looks at its own copy, which is still due. A value that is missing is
still made once.

## Responses

[`@ns.response`](responses.md) does not share a call between requests that
arrive together while nothing is kept: each calls its endpoint. Cache the
costly part of such an endpoint with `@ns.cached`, where all of the above
applies. Or put [`CoalescingMiddleware`](../traffic/coalescing.md) in front,
which answers requests for the same thing at the same moment with one call,
kept or not: [Putting them together](../traffic/together.md#with-a-response-cache)
has where it goes.
