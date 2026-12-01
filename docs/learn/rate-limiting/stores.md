# Stores

A store is where the counts are kept. paceapi comes with two, and the choice
between them is whether your app runs as one process or several.

## In memory

With no store given, a limiter keeps its counts in the memory of the process.
There is nothing to set up, which makes it right for development, for tests and
for an app that runs as a single process.

It cannot be shared. With four workers each keeps its own counts, so a caller
can get up to four times the limit, and the counts are gone when a process
restarts. It is bounded: the store holds up to 100,000 buckets and drops the
ones written longest ago beyond that, so a flood of made-up keys cannot use up
your memory.

## Redis

Give the limiter a [`RedisStore`][paceapi.stores.redis.RedisStore] and every
process shares one count:

```python
--8<-- "examples/redis_store.py:store"
```

It needs redis-py 5.0.1 or newer, which comes with the `redis` extra:

```bash
pip install "paceapi[redis]"
```

The whole app is in
[`examples/redis_store.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/redis_store.py).
Nothing else about your limits changes.

- **The client is yours.** The store uses the client you give it and never
  closes it. It can be the same one the rest of your app uses.
- **One round trip for each limit.** A limit is checked and counted by one
  script inside Redis, however many rates it has. That also makes it exact:
  two requests arriving at the same moment can never both take the last place.
- **One clock.** The time comes from the Redis server, so your processes agree
  even when their own clocks do not.
- **Nothing left behind.** A bucket's key expires when its count no longer
  matters, so callers who stop calling cost nothing.
- **Valkey works too.** The store is tested against Redis 7, Redis 8 and
  Valkey 8.

### Sharing a server

Every key starts with `pace`. If two apps share a server and must not share
counts, give each limiter its own prefix: `Limiter(store, prefix="billing")`.

### Clusters

Pass a `redis.asyncio.RedisCluster` client and the store works the same way. A
cluster only runs a script whose keys all live on one node, so the keys of one
limit are written to land together. You do not need to do anything.

### When Redis is short of memory

Counts are small and expire on their own, but a server can still fill up with
other data. What happens then depends on its `maxmemory-policy`:

- With an eviction policy, Redis may drop a counter early. That caller's count
  starts again, so the limit is briefly more generous than you set it.
- With `noeviction`, which is Redis's default, writes fail. The limiter treats
  that as it treats any other failure of the store.

For limits that must hold, give Redis room to spare or an instance of its own.

### When Redis cannot be reached

A limiter decides what a failed store means through `on_store_error`. The
default, `"allow"`, lets the request through and logs the failure, because a
rate limiter that takes your API down with it is worse than one that is
briefly absent. `"deny"` turns requests away, and `"raise"` raises the
store's error for your own handling.

### An algorithm of your own

The three built-in algorithms run inside Redis. One you write yourself works
too, without any Lua: its `step` runs in your process, between a read and a
write that only goes through if nothing changed in the meantime. That costs two
round trips for each limit, and more when many requests for one caller arrive
at the same moment.

## A store of your own

A store is anything with the `apply` method of
[`LimiterStore`][paceapi.stores.limiting.LimiterStore]. The rules it has to
keep are written there, and [`evaluate`][paceapi.stores.limiting.evaluate] does
the part that is the same for every store.
