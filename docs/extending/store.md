# A store of your own

A store is where counts and cached values are kept. paceapi has one in memory
and one for Redis and Valkey. Anything else, a database you already run for
one, is a class with a few methods. There is nothing to inherit from: a store
is whatever has the methods.

This page builds a limiter's store on SQLite, which every Python has, and then
says what a cache's store has to do.

## A limiter's store

A limiter's store has one method, `apply`. It is handed some buckets, and a
cost to count against all of them at once:

```python
--8<-- "examples/store_sqlite.py:store"
```

A limiter takes it as it takes any store:

```python
--8<-- "examples/store_sqlite.py:limiter"
```

The whole file is
[`examples/store_sqlite.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/store_sqlite.py).

### What a store never does

It never decides anything. An [algorithm](algorithm.md) is a function from one
state to the next, and each [`Bucket`][paceapi.stores.limiting.Bucket] carries
its own. The store reads the state each bucket has, hands the states to
[`evaluate`][paceapi.stores.limiting.evaluate], and keeps what comes back. So
every algorithm works with every store, one you write yourself included.

A state is a short tuple of numbers. Keep it however you like, as long as it
comes back the same: JSON in the example.

### The rules

They are set out on
[`LimiterStore`][paceapi.stores.limiting.LimiterStore]. The ones that take
care:

- **All of it or none of it.** One call counts against several buckets, a
  limit for a second and a limit for a day, say. The new states are kept only
  if every bucket had room, or the cost was forced: `evaluate` gives `None`
  for the states when they are not to be kept. And reading the states and
  writing them back is one step that nothing else can come between, or two
  requests at once are both counted as the first. The example opens a
  transaction that takes the write lock before it reads.
- **A state has a time to live.** Each decision says how long its state means
  anything, in `reset_after`. Keep the state until `now + reset_after` and no
  longer: a store that never forgets grows without end. A `reset_after` of
  nought means there is nothing to keep, and whatever was stored is removed.
- **A state that holds nothing is still a state.** An algorithm may hand back
  an empty tuple, and must be handed it again: it is not the same as none.
- **Whose clock.** `now` is the time to count by. `None` asks for the store's
  own clock. A store that several machines share should take the time from
  the one place they all agree on, as the Redis store takes it from the
  server.
- **It can be cancelled.** A limiter gives a call only so long, and stops
  waiting for one that takes longer. A cancelled call must leave the store
  usable. It may or may not have been counted.
- **A negative cost is a `ValueError`.** `evaluate` raises it. Nothing hands
  quota back.

### If your store runs only so many calls at once

A store with a pool of connections makes the rest wait their turn. Give it a
`turn` method as well, as
[`QueueingStore`][paceapi.stores.limiting.QueueingStore] describes, and a
limiter waits there first and starts its timeout only once the wait is over.
Without it, a limiter cannot tell a long line from a slow server, and a burst
looks like an outage.

The example is such a store, and is left without `turn` to stay short. Every
call waits for SQLite's one write lock, and a burst that takes longer to
count than the limiter's `store_timeout` is answered as a store in trouble
is: let through, by default.

### Holding it to the rules

The project's own stores are held to one set of tests, and so can yours be.
[`tests/stores/conformance.py`](https://github.com/rushilsrivastava/paceapi/blob/main/tests/stores/conformance.py) is a class
of tests that asks only for a `store` fixture: copy it beside your own tests,
subclass it, and give it your store. The example above passes all of it,
with tests of its own for what is particular to a file that several
processes share. One rule it does not try for you is cancellation: stop a
call to your own store halfway, and see that the next one works.

```python
--8<-- "tests/examples/test_extending.py:contract"
```

## A cache's store

A cache's store has five methods, set out on
[`CacheStore`][paceapi.stores.caching.CacheStore]. It holds values under keys,
and *tokens* under names. A token is a unique value that stands for "nothing
under this name has been invalidated since". Every value records the tokens it
was written under, and a cache calls a value stale when one of them has
changed. That is how
[invalidation is one write](../learn/caching/invalidation.md), whatever is
kept.

What takes care:

- **`read` gives the value and the tokens as they are at one moment.** A
  token read a moment before the value can make a fresh value look stale,
  which costs a miss. One read after it could make a stale value look fresh,
  and must not happen.
- **`write` with `seen=` is a comparison and a write in one step.** The value
  is kept only if every token still has the value the writer saw. That is
  what keeps a value that was being worked out during an invalidation from
  being kept after it.
- **A token that is asked for and is not there is made**, with a value it has
  never had. A store may drop a token at any time, for want of room: what
  was written under the old one is then a miss, and never a wrong answer.
- **`sweep` works in steps.** A store with a great many values must not hold
  up everything else while it removes some of them.

A store that can also hold a lock, the two methods of
[`LockingStore`][paceapi.stores.caching.LockingStore], lets a cache make a
value [once among several processes](../learn/caching/stampedes.md).

Two more rules the tests hold a store to: a time to live of nought or less
keeps nothing and removes what was there, and a write or a removal can renew
one token in the same step (`renew=`), which cannot be asked for together
with `seen=`.

The tests the project holds its own cache stores to are
[`tests/stores/cache_conformance.py`](https://github.com/rushilsrivastava/paceapi/blob/main/tests/stores/cache_conformance.py)
and
[`tests/stores/lock_conformance.py`](https://github.com/rushilsrivastava/paceapi/blob/main/tests/stores/lock_conformance.py).
Each is a class to subclass, as above. The first asks for a `store` fixture
and one method of your own, `forget`, that drops a token as a store short of
room would. The second asks for a `locks` fixture. The memory store's side
of this,
[`paceapi/stores/_memory_cache.py`](https://github.com/rushilsrivastava/paceapi/blob/main/src/paceapi/stores/_memory_cache.py), is the one to
read first: it is the rules with nothing else in the way.
