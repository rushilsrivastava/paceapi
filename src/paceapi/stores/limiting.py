"""The contract between rate-limiting algorithms and the stores that run them."""

from dataclasses import dataclass
from typing import ClassVar, Protocol

from paceapi.rates import Rate

type State = tuple[float, ...]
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

    - Whether the cost fits, and ``retry_after``, are worked out from the
      state before this step's cost is applied.
    - The cost is applied when it fits or when ``force`` is true. ``allowed``
      reports whether it fitted, even when forced.
    - ``remaining`` and ``reset_after`` describe the state after the step.
    - ``retry_after`` is zero when the cost fits. When the cost is larger than
      the whole limit it can never fit, and ``retry_after`` is the rate's period.
    - ``reset_after`` is the time until the returned state is equivalent to no
      state at all. Stores use it as the state's time to live.
    - If ``now`` is earlier than the state's own time, the step behaves as if
      no time had passed.
    """

    name: ClassVar[str]
    """A short, stable identifier. It becomes part of every bucket's key."""

    def step(
        self, state: State | None, rate: Rate, now: float, cost: int, *, force: bool
    ) -> tuple[State, Decision]:
        """Apply a cost at a point in time.

        Args:
            state: What an earlier step returned for this bucket, or ``None``
                when there is nothing stored.
            rate: The rate to enforce.
            now: The current time in seconds.
            cost: How much to consume. Zero inspects without consuming.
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
