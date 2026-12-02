# First steps

A cache keeps a value for a while, so that it need not be worked out every time
it is asked for. This page keeps a user's profile, drops it when the profile
changes, and says where the values live.

## A cache and a namespace

```python
--8<-- "examples/cache_basics.py:cache"
```

The whole app is in
[`examples/cache_basics.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/cache_basics.py).

Every value has a place of three parts:

- **A namespace**, such as `user`: one kind of thing your app keeps.
  `cache.namespace("user")` gives the handle for it, and asking twice gives the
  same place.
- **An entity** within it, such as user 42. `users.scope(42)` narrows the
  handle to that one user. Values that belong to nobody in particular are kept
  on the namespace itself, with no scope.
- **A resource**, such as `profile`: the name of the value.

`get_or_set` looks for the value and, when it is not there, calls the function
it was given and keeps what that returns. Requests that ask for the same
missing value at the same moment share one call.

The three parts are what make invalidation cheap. `users.scope(42).invalidate()`
makes everything kept for user 42 out of date in one step, without knowing what
that is. [Invalidation](invalidation.md) has the rest.

## How long a value is kept

Every value has a time to live, in seconds, and is gone when it is up. It can be
given in three places, and the nearest one wins: on the call (`ttl=60`), on the
namespace, or on the cache. With none of the three, keeping a value is an
error: nothing is kept for ever by accident.

## Getting, setting and deleting

`get_or_set` is the one most code needs. The three it is made of are there too:

- `await users.scope(42).get("profile")` gives the value, or `None`, or a
  default of your choosing.
- `await users.scope(42).set("profile", profile)` keeps a value, in place of
  whatever was there.
- `await users.scope(42).delete("profile")` removes one.

What comes back is a copy. Changing it changes nothing in the cache.

## Values with a type

A value is kept as JSON: text, numbers, true and false, `None`, and lists and
dictionaries of those. Anything richer is declared with a type:

```python
--8<-- "examples/cache_typed.py:typed"
```

A value declared with a type is written and read back through Pydantic, so a
model comes back as the model, a `Decimal` as a `Decimal` and a date as a date.
That needs Pydantic 2.7 or newer, which an app on a recent FastAPI has
already. `pip install "paceapi[pydantic]"` brings it otherwise.
Get it with the same type it was set with: a value kept as one type is not
found when it is asked for as another.

A model that gains, loses or changes a field no longer reads what the old one
kept. The old values are misses, and are replaced as they are asked for, so a
deploy that changes a model needs nothing cleared.
[Deploys and schema changes](deploys.md) covers the cases this does not catch.

Two more things can be kept:

- **Anything Python can pickle**, with
  [`PickleSerializer`][paceapi.cache.serializers.PickleSerializer] on the
  cache or on one namespace. Unpickling runs code, so use it only with a store
  that nothing you do not trust can write to.
- **Any format of your own**, with a
  [`Serializer`][paceapi.cache.serializers.Serializer]: a name and three
  small methods that turn a value into bytes and back.

## Where values are kept

With no store given, a cache keeps its values in the memory of the process.
That needs no setup and is right for development, for tests and for an app that
runs as one process. It is not shared: four workers each keep their own values,
and an invalidation in one is not seen by the others. It is bounded by number,
at 10,000 values by default, and beyond that the one used longest ago makes
room.

Give the cache a [`RedisStore`][paceapi.stores.redis.RedisStore] and every
process shares one:

```python
--8<-- "examples/cache_redis.py:store"
```

It needs redis-py 8 or newer, which comes with the `redis` extra:

```bash
pip install "paceapi[redis]"
```

- **The client is yours.** The store uses the client you give it and never
  closes it. It can be the one your limiter uses, and the one the rest of your
  app uses.
- **One round trip for each call**, on one server: a value is read, or
  written, by one script inside Redis. On Redis Cluster a call takes a few
  more. Two of a value's tokens live in slots of their own, and each is read,
  and on a write kept alive, by a command of its own.
- **Nothing left behind.** Values run out on the server when their time is up.
- **Two caches on one server need a prefix each**, given as `prefix=` on the
  cache. The store itself can be shared, by caches and by a limiter.
- **A client made with `decode_responses=True` hands back text.** Through one,
  a cache can keep JSON and cannot keep pickles.

### Memory in front of Redis

```python
--8<-- "examples/cache_tiered.py:tiered"
```

A [`TieredStore`][paceapi.stores.tiered.TieredStore] keeps a copy of what it
reads from another store in the memory of the process, for `local_ttl`
seconds. A value in steady demand then costs a round trip once in that time,
and not once a request.

What it gives up is exact. For up to `local_ttl` seconds after anyone else
changes something, this store can still serve its copy. Anyone else is another
process, and also another `TieredStore` over the same store in this one. A
change made through the same cache is seen through it at once. So it suits what
is read far more than it changes, and not what each user must read as they
wrote it. Choose it for one cache, and give another cache the store itself.

A copy is timed by the process's own clock, which does not run while a machine
is suspended. A virtual machine that is frozen and woken serves its copies for
the time they had left.

## When the store fails

A cache is there to save work, never to be in the way. If the store cannot be
read, the value is worked out and returned as if it had not been cached, and
the caller is none the wiser. If a change cannot be made, a `set` or an
invalidation, the error is raised to whoever asked for it: a change that was
lost without a word would leave stale data behind.

`store_timeout` on the cache is the longest one call to the store may take. It
is one second by default. A store that fails is logged on the `paceapi` logger,
at most once a minute while it lasts, and told to whatever is watching the
cache: give `Cache(observers=[...])` a
[`CacheObserver`][paceapi.observe.CacheObserver] to count hits, misses and
failures yourself.

## In tests

A test that is not about caching can switch the cache off for a while. Every
value is then worked out each time, and the store is never touched:

```python
--8<-- "tests/examples/test_cache_examples.py:disabled"
```

`Cache(enabled=False)` does the same for a whole app, from a setting.

A change asked for while the cache is off, a `set` or an invalidation, is not
forgotten. When the cache is on again, everything it kept before is out of
date, so that nothing the change would have touched is served.

A test that is about caching should not wait for time to pass. Give the cache a
clock and move it:

```python
--8<-- "tests/examples/test_cache_examples.py:clock"
```
