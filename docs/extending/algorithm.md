# An algorithm of your own

An algorithm says what "five a minute" means: five in each minute of the
clock, five in any sixty seconds, a bucket of five that refills.
[Algorithms](../concepts/algorithms.md) compares the three that are built in.
One of your own is a class with a name and one method.

## A window that begins with the first request

The built-in fixed window is aligned to the clock: everyone's minute ends at
the same moment. This one gives each caller a window of their own, which
begins when they first ask:

```python
--8<-- "examples/algorithm_window.py:algorithm"
```

A limiter is given it when it is made:

```python
--8<-- "examples/algorithm_window.py:limiter"
```

The whole file is
[`examples/algorithm_window.py`](https://github.com/rushilsrivastava/paceapi/blob/main/examples/algorithm_window.py).

## What an algorithm is

A pure function from one state to the next. It keeps nothing itself. A
[store](store.md) hands it the state of one bucket, a short tuple of numbers
or `None` when it has none, and keeps what comes back. So one algorithm works
with every store, and can be tested with no store at all.

`step` is given the state, the rate, the time, a cost, and whether the cost
is forced. It returns the new state and a
[`Decision`][paceapi.stores.limiting.Decision].

## The rules

They are set out on [`Algorithm`][paceapi.stores.limiting.Algorithm]. Each is
there because a store, or a limiter, relies on it:

- **Whether the cost fits is worked out before it is counted**, and so is
  `retry_after`. The cost is counted when it fits, or when it is forced.
  `allowed` says whether it fitted, forced or not.
- **A cost of nought is a look.** It counts nothing and changes nothing.
  The first draft of the example above let a look begin a window, and the
  project's tests said so.
- **`retry_after` is nought when the cost fits.** When the cost is more than
  the whole limit it never will, and `retry_after` is the rate's period.
- **`reset_after` is how long the state says anything.** After that long, the
  state handed back is as good as none, and a store drops it. A bucket that
  nothing was counted against says nought, and nothing is kept for it. An
  algorithm that asks for too little forgets what it counted, and one that
  asks for too much fills the store.
- **A clock can be set back.** If `now` is earlier than the state's own time,
  the step behaves as if no time had passed. State from more than a period
  ahead is thrown away, so that a clock that was set back cannot shut a
  bucket for long.
- **The name is part of every key.** Two algorithms never read each other's
  state. If you change what the state means, change the name.

## Holding it to the rules

The built-in algorithms are held to four properties, each tried against
timelines that [Hypothesis](https://hypothesis.readthedocs.io/) makes up, a
hundred at a time:
[`tests/ratelimit/test_algorithm_contract.py`](https://github.com/rushilsrivastava/paceapi/blob/main/tests/ratelimit/test_algorithm_contract.py),
with the helper beside it,
[`replay.py`](https://github.com/rushilsrivastava/paceapi/blob/main/tests/ratelimit/replay.py).
The example is held to the same four:

```python
--8<-- "tests/examples/test_extending.py:rules"
```

They found two mistakes in the example while this page was being written,
neither of which a handful of hand-written cases would have: a look that
began a window, and a state that outlived what it had told the store.

The four are not all of the rules. Their timelines never force a cost and
never set the clock back, so an algorithm that ignores `force`, or one that a
clock set back shuts for an hour, passes all four. Those two rules want
cases written by hand, as each built-in algorithm has and as the example has
here:

```python
--8<-- "tests/examples/test_extending.py:by-hand"
```

## In Redis

The three built-in algorithms run inside Redis, as one script. One of your
own runs in your process, between a read and a write that only goes through
if nothing changed meanwhile: two round trips, and a write that can lose to
another process's and be tried again.
[Stores](../learn/rate-limiting/stores.md#an-algorithm-of-your-own) has what
that costs. It is correct at any load, and for a limit that is busy across
many processes the built-in ones are quicker.
