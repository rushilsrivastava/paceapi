"""The contract between rate-limiting algorithms and the stores that run them."""

from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from paceapi.rates import Rate

type BucketState = tuple[float, ...]
"""What an algorithm remembers about one bucket: a short tuple of numbers."""


@dataclass(frozen=True, slots=True)
class Decision:
    """The outcome of asking whether a cost fits within a rate.

    Attributes:
        allowed: Whether the cost fitted.
        rate: The rate this decision is about.
        remaining: Whole units still available right now. Never negative.
        reset_after: Seconds until the bucket is as good as new.
        retry_after: Seconds until the same cost would fit. Zero when allowed.
    """

    allowed: bool
    rate: Rate
    remaining: int
    reset_after: float
    retry_after: float

    @property
    def limit(self) -> int:
        """The limit of the rate this decision is about."""
        return self.rate.limit


class Algorithm(Protocol):
    """A rate-limiting algorithm: a pure function from one state to the next.

    An algorithm keeps nothing itself. A store hands it the state for one
    bucket and saves what comes back, so the same algorithm works with every
    store. Each implementation obeys these rules:

    - Whether the cost fits, and `retry_after`, are worked out from the
      state before this step's cost is applied.
    - The cost is applied when it fits or when `force` is true. `allowed`
      reports whether it fitted, even when forced.
    - `remaining` and `reset_after` describe the state after the step.
    - `retry_after` is zero when the cost fits. When the cost is larger than
      the whole limit it can never fit, and `retry_after` is the rate's period.
    - `reset_after` is the time until the returned state is equivalent to no
      state at all. Stores use it as the state's time to live.
    - If `now` is earlier than the state's own time, the step behaves as if
      no time had passed. State more than one period ahead of `now` is
      discarded, so a clock that was set back cannot freeze a bucket for long.
    """

    @property
    def name(self) -> str:
        """A short, stable identifier. It becomes part of every bucket's key."""
        ...

    def step(
        self, state: BucketState | None, rate: Rate, now: float, cost: int, *, force: bool
    ) -> tuple[BucketState, Decision]:
        """Apply a cost at a point in time.

        Args:
            state: What an earlier step returned for this bucket, or `None`
                when there is nothing stored.
            rate: The rate to enforce.
            now: The current time in seconds.
            cost: How much to consume. Zero inspects without consuming. It is
                never negative; stores refuse that before calling this.
            force: Apply the cost even if it does not fit.

        Returns:
            The state to store, and the decision.
        """
        ...


@dataclass(frozen=True, slots=True)
class Bucket:
    """One counter: where its state is stored, which algorithm owns it, and its rate.

    Attributes:
        key: The storage key for this bucket's state.
        algorithm: The algorithm that reads and writes the state.
        rate: The rate the bucket enforces.
    """

    key: str
    algorithm: Algorithm
    rate: Rate


class LimiterStore(Protocol):
    """Where bucket state is kept, and where algorithms are run against it.

    A store obeys these rules:

    - `apply` is atomic across all its buckets: either every bucket's new
      state is stored, or none is.
    - New states are stored only when every bucket fits, or when `force` is
      true.
    - A stored state expires `decision.reset_after` seconds after `now`.
      A `reset_after` of zero stores nothing and removes whatever was stored
      under that key.
    - `now=None` means the store's own clock.
    - `apply` may be cancelled at any `await`, as a limiter does when a call
      takes longer than its timeout. A cancelled call must leave the store
      usable, and may or may not have been counted.
    - A negative `cost` raises `ValueError`. Nothing hands quota back.

    Callers pass each bucket key at most once per call.
    """

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision]:
        """Apply one cost to several buckets as a single atomic step.

        Args:
            buckets: The buckets the cost counts against.
            cost: How much to consume from each bucket.
            force: Store the result even if a bucket cannot fit the cost.
            now: The current time in seconds, or `None` for the store's clock.

        Returns:
            One decision per bucket, in the order the buckets were given.
        """
        ...


@runtime_checkable
class QueueingStore(LimiterStore, Protocol):
    """A store whose calls wait in line, and that lets a limiter see the line.

    A store that runs only so many calls at once makes the rest wait, as
    [`RedisStore`][paceapi.stores.redis.RedisStore] does to stay inside its
    connection pool. A limiter that timed a call from the moment it joined
    the line could not tell a long line from a slow server, and a burst would
    look like an outage. So where a store has `turn`, a limiter waits there
    first, and starts its timeout only once the wait is over.

    A store with nothing to wait in line for has no need of this. One that
    wraps a store which has `turn` should pass it on.
    """

    def turn(self, buckets: Sequence[Bucket]) -> AbstractAsyncContextManager[LimiterStore]:
        """Wait in line for one step on some buckets.

        Args:
            buckets: The buckets the step is going to be applied to.

        Returns:
            An async context manager. Entering it waits for as long as the
            line takes, and gives a store whose `apply` takes the same
            buckets without waiting in line again. Leaving it gives the
            place in line up.
        """
        ...


def evaluate(
    buckets: Sequence[Bucket],
    states: Sequence[BucketState | None],
    *,
    cost: int,
    force: bool,
    now: float,
) -> tuple[list[BucketState] | None, list[Decision]]:
    """Step every bucket, and say whether the results may be stored.

    This is the all-or-nothing rule in one place, for stores that run
    algorithms in the same process.

    Args:
        buckets: The buckets the cost counts against.
        states: The stored state for each bucket, or `None` where there is none.
        cost: How much to consume from each bucket.
        force: Store the result even if a bucket cannot fit the cost.
        now: The current time in seconds.

    Returns:
        The new state for each bucket, or `None` if nothing may be stored
        because a bucket was denied; and one decision per bucket.

    Raises:
        ValueError: If `cost` is negative.
    """
    if cost < 0:
        msg = f"cost must not be negative; got {cost!r}."
        raise ValueError(msg)
    steps = [
        bucket.algorithm.step(state, bucket.rate, now, cost, force=force)
        for bucket, state in zip(buckets, states, strict=True)
    ]
    decisions = [decision for _, decision in steps]
    if force or all(decision.allowed for decision in decisions):
        return [state for state, _ in steps], decisions
    return None, decisions
