# Custom algorithms

An algorithm defines how a rate such as `5/minute` is enforced. [Algorithms](../concepts/algorithms.md) compares the three built-ins. A custom one is a class with a `name` and a `step()` method.

## Example: per-caller windows

The built-in `FixedWindow` is clock-aligned, so every caller's window ends at the same instant. This algorithm starts each caller's window at their first request:

```python
--8<-- "examples/algorithm_window.py:algorithm"
```

Pass it when constructing the limiter. An algorithm applies to every limit that `Limiter` creates:

```python
--8<-- "examples/algorithm_window.py:limiter"
```

Full example: [`examples/algorithm_window.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/algorithm_window.py).

## Contract

An [`Algorithm`][paceapi.stores.limiting.Algorithm] is a pure function over state: `step(state, rate, now, cost, *, force)` returns the new state and a [`Decision`][paceapi.stores.limiting.Decision]. It keeps nothing itself. The [store](store.md) passes in one bucket's state (a short tuple of numbers, or `None` when nothing is stored) and persists what comes back, so an algorithm works with any store and can be unit-tested without one.

- **Decide before counting:** Compute whether the cost fits, and `retry_after`, before applying it. Apply the cost when it fits or when `force=True`. `allowed` reports whether it fit, forced or not.
- **Zero cost is a peek:** `cost=0` consumes nothing and changes nothing. It must not start a window.
- **`retry_after`:** `0` when the cost fits; one full `period` when `cost > limit`, since it can never fit.
- **`reset_after` is the state's TTL:** After that long, the returned state is equivalent to none and the store drops it. Return `0` when nothing was counted. Too short forgets usage; too long bloats the store.
- **Clock regressions:** When `now` is earlier than the state's own time, behave as if no time has passed. Discard state from more than one period ahead so a clock jump cannot lock a bucket for long.
- **`name` namespaces state:** It is part of every storage key, so two algorithms never read each other's state. Change it whenever the meaning of the state changes.

## Contract tests

[`tests/ratelimit/test_algorithm_contract.py`](https://github.com/rushilsrivastava/paceapi/blob/main/tests/ratelimit/test_algorithm_contract.py) holds four [Hypothesis](https://hypothesis.readthedocs.io/) properties that the built-ins pass (100 generated timelines each, using the helper in [`replay.py`](https://github.com/rushilsrivastava/paceapi/blob/main/tests/ratelimit/replay.py)). Run them against your algorithm:

```python
--8<-- "tests/examples/test_extending.py:rules"
```

The properties never force a cost and never move the clock backwards, so an algorithm that ignores `force`, or that locks a bucket after a clock regression, passes all four. Cover those two rules with explicit cases:

```python
--8<-- "tests/examples/test_extending.py:by-hand"
```

## With `RedisStore`

Built-in algorithms run inside Redis as a single Lua script. Custom algorithms run in your process with optimistic read-modify-write (2 round trips, retried under contention). That is correct at any load, but slower than the built-ins on hot keys shared across many processes. See [Custom algorithms with `RedisStore`](../learn/rate-limiting/stores.md#custom-algorithms-with-redisstore).
