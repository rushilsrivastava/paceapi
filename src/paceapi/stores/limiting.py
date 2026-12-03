"""The contract between rate-limiting algorithms and the stores that run them."""

from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from paceapi.rates import Rate

type BucketState = tuple[float, ...]
"""The state an algorithm stores for one bucket: a short tuple of numbers."""


@dataclass(frozen=True, slots=True)
class Decision:
    """The result of checking whether a cost fits within a rate.

    Attributes:
        allowed: Whether the cost fit.
        rate: The rate the decision applies to.
        remaining: Whole units still available now. Never negative.
        reset_after: Seconds until the bucket is fully reset.
        retry_after: Seconds until the same cost would fit. Zero when allowed.
    """

    allowed: bool
    rate: Rate
    remaining: int
    reset_after: float
    retry_after: float

    @property
    def limit(self) -> int:
        """The limit of the rate the decision applies to."""
        return self.rate.limit


class Algorithm(Protocol):
    """A rate-limiting algorithm: a pure function from one state to the next.

    An algorithm holds no state of its own. A store passes it the state for
    one bucket and persists the state it returns, so the same algorithm works
    with every store. Every implementation follows this contract:

    - **Decide before counting:** Whether the cost fits, and `retry_after`,
      are computed from the state before this step's cost is applied.
    - **Applying the cost:** The cost is applied when it fits or when `force`
      is true. `allowed` reports whether it fit, even when forced.
    - **`remaining` and `reset_after`:** Both describe the state after the
      step.
    - **`retry_after`:** Zero when the cost fits. A cost larger than the
      whole limit can never fit, and `retry_after` is then the rate's period.
    - **`reset_after` is the state's TTL:** It is the time until the returned
      state is equivalent to no state at all. Stores use it as the state's
      time to live.
    - **Clock regressions:** If `now` is earlier than the state's own time,
      the step behaves as if no time had passed. State more than one period
      ahead of `now` is discarded, so a clock that was set back cannot lock a
      bucket for long.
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
            state: The state an earlier step returned for this bucket, or
                `None` when nothing is stored.
            rate: The rate to enforce.
            now: The current time in seconds.
            cost: The amount to consume. Zero peeks without consuming. It is
                never negative: stores reject a negative cost before calling
                this.
            force: Apply the cost even if it does not fit.

        Returns:
            The state to store, and the decision.
        """
        ...


@dataclass(frozen=True, slots=True)
class Bucket:
    """One counter: its storage key, the algorithm that owns its state, and its rate.

    Attributes:
        key: The storage key for this bucket's state.
        algorithm: The algorithm that reads and writes the state.
        rate: The rate the bucket enforces.
    """

    key: str
    algorithm: Algorithm
    rate: Rate


class LimiterStore(Protocol):
    """Stores bucket state and runs algorithms against it.

    A store follows this contract:

    - **Atomic:** `apply` is atomic across all its buckets: either every
      bucket's new state is stored, or none is.
    - **All-or-nothing:** New states are stored only when the cost fits every
      bucket, or when `force` is true.
    - **TTL from `reset_after`:** A stored state expires
      `decision.reset_after` seconds after `now`. A `reset_after` of zero
      stores nothing and deletes any state stored under that key.
    - **Clock source:** `now=None` means the store's own clock.
    - **Cancellation-safe:** `apply` may be cancelled at any `await`, as a
      limiter does when a call exceeds its timeout. A cancelled call must
      leave the store usable, and may or may not have been counted.
    - **Negative cost:** A negative `cost` raises `ValueError`. Quota is
      never refunded.

    Callers pass each bucket key at most once per call.
    """

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision]:
        """Apply one cost to several buckets as a single atomic step.

        Args:
            buckets: The buckets the cost counts against.
            cost: The amount to consume from each bucket.
            force: Store the result even if a bucket cannot fit the cost.
            now: The current time in seconds, or `None` for the store's clock.

        Returns:
            One decision per bucket, in the order the buckets were given.
        """
        ...


@runtime_checkable
class QueueingStore(LimiterStore, Protocol):
    """A store that queues its calls and exposes the queue to a limiter.

    A store that bounds its in-flight calls queues the rest, as
    [`RedisStore`][paceapi.stores.redis.RedisStore] does to stay within its
    connection pool. A limiter that timed a call from the moment it was
    queued could not distinguish a long queue from a slow server, and a burst
    would look like an outage. Where a store has `turn`, a limiter waits
    there first and starts its timeout only once the wait is over.

    A store that never queues its calls does not need this. A store that
    wraps one with `turn` should forward it.
    """

    def turn(self, buckets: Sequence[Bucket]) -> AbstractAsyncContextManager[LimiterStore]:
        """Queue for one step on a set of buckets.

        Args:
            buckets: The buckets the step will be applied to.

        Returns:
            An async context manager. Entering it waits in the queue for as
            long as that takes, and yields a store whose `apply` takes the
            same buckets without queueing again. Exiting it releases the
            slot.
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
    """Step every bucket and report whether the results may be stored.

    This implements the all-or-nothing rule in one place, for stores that
    run algorithms in the same process.

    Args:
        buckets: The buckets the cost counts against.
        states: The stored state for each bucket, or `None` where there is none.
        cost: The amount to consume from each bucket.
        force: Store the result even if a bucket cannot fit the cost.
        now: The current time in seconds.

    Returns:
        The new state for each bucket, or `None` if nothing may be stored
        because a bucket denied the cost; and one decision per bucket.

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
