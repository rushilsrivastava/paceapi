# Invalidation

A cached value is right until what it was made from changes. This page is about
telling the cache that it has.

## As much as changed, and no more

```python
--8<-- "examples/cache_invalidation.py:levels"
```

The whole app is in
[`examples/cache_invalidation.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/cache_invalidation.py).

There are four levels, and each is one call:

| Call | What is out of date |
|---|---|
| `users.scope(42).invalidate("orders")` | One resource of one entity |
| `users.scope(42).invalidate()` | Everything kept for that entity |
| `users.invalidate()` | Everything in the namespace, for every entity and for none |
| `cache.invalidate()` | Everything the cache keeps |

On a namespace with no scope, `users.invalidate("defaults")` is the one resource
of that name that belongs to no entity. It is not every user's resource of
that name.

Each call is one small write to the store, however much it covers. Nothing is
looked for and nothing is removed: what was cached can no longer be read, and
is replaced as it is asked for or runs out its time.

## On the function that writes

Most invalidation belongs next to the write that causes it.
[`@ns.invalidates`][paceapi.cache.namespace.Namespace.invalidates] goes on the
function, or the endpoint, that changes the data:

```python
--8<-- "examples/cache_responses.py:responses"
```

The function runs first. If it raises, nothing is invalidated. With a `scope`
it is that entity's resource, and without a resource it is everything of the
entity.

## After the commit, not before

An invalidation says "what is kept is out of date from now". That is only
true once the write can be read by others. In many FastAPI apps it cannot be
when the endpoint returns: the database session comes from a dependency that
yields, and is committed there afterwards. Invalidate on the endpoint, and a
request that reads between the two finds nothing kept, asks the database, is
told what was there before, and keeps that for its whole time to live.

So invalidate where the commit is:

```python
--8<-- "examples/cache_after_commit.py:session"
```

```python
--8<-- "examples/cache_after_commit.py:write"
```

Where one function both writes and commits, `@ns.invalidates` on that
function is right as it stands: it runs when the function has returned. The
whole app is in
[`examples/cache_after_commit.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/cache_after_commit.py).

## When the new value is in hand

```python
--8<-- "examples/cache_invalidation.py:set"
```

`set` keeps a value in place of the old one, and `delete` removes one. Both
count as a change to that resource, so anything else kept under the same name
is out of date with it: the value another release of your app kept, for one.

`set` after a write is right where one writer at a time changes the thing.
Two writers that each `set` what they wrote can finish in the other order
than their writes did, and the older value is then the one kept. Where two
can write at once, invalidate, and let the next read load what the database
has.

## A value that was on its way

A request starts loading a value. Before it finishes, another request changes
the data and invalidates. The first request now holds a value made from data
that has gone.

That value is returned to whoever asked for it, and is not kept. A value is
only kept if nothing above it was invalidated while it was being made, and the
store checks that as it writes. The same holds for a `set` or a `delete` of
the same name. So an invalidation cannot be undone by a slow load that started
before it.

## Getting the room back

```python
--8<-- "examples/cache_invalidation.py:purge"
```

`purge()` invalidates and then removes, on a cache, a namespace or one entity.
It is housekeeping. After `invalidate()` alone nothing stale can be read, so a
purge is for when the room is wanted before the values would run out by
themselves. On Redis it works through the keys in steps and never holds the
server up.

## Why it is one step

Each level has a token in the store: a small random value. A value is kept
together with the tokens it was written under, for the cache, the namespace,
the entity and the resource. Reading a value reads the tokens as they are now,
and a value whose tokens have changed is a miss.

Invalidating replaces one token. That is why it costs the same for one value
as for a million, why there is no list of keys to keep, and why it cannot miss
a value that was written at the same moment.

## What can undo one

The tokens live in the store, so an invalidation is as lasting as the store's
writes are.

- **A Redis failover can lose the last writes.** If the server that took an
  invalidation fails before its replica has it, the replica comes up with the
  old token, and what was kept under it reads as fresh again until it runs
  out. A server restored from a snapshot does the same for everything since
  the snapshot. Keep the time to live short for anything that must not come
  back.
- **A token that the server drops is safe.** A server short of memory may
  evict one. It comes back with a value it never had, so what was kept under
  it is a miss, never a wrong answer.
- **The memory store is one process.** An invalidation in one worker is not
  seen by another. Use a shared store when there is more than one.

## Incidents

`cache.invalidate()` is the tool for the day something wrong was cached: one
call, and nothing kept before it is served again. It does not have to be
followed by anything. [Deploys and schema changes](deploys.md) says why a
deploy does not need it.

With a [`TieredStore`](first-steps.md#memory-in-front-of-redis) there is a
moment to wait out. Every other process may go on answering from the copy in
its own memory for up to `local_ttl` seconds, two by default, after the call
has returned.

And what a browser was told it may keep, with `client_ttl`, it keeps until
that time is up. Nothing done on the server reaches it.
