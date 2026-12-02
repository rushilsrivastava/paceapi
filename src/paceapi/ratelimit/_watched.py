"""One store, a limit on how long it may take, and the memory of how it has been doing."""

import asyncio
import time
from collections.abc import Callable, Sequence
from typing import Final, cast, final

from paceapi._deadlines import given
from paceapi.clock import Clock
from paceapi.ratelimit._timing import can_time, within
from paceapi.stores.limiting import Bucket, Decision, LimiterStore, QueueingStore
from paceapi.stores.memory import MemoryStore

_DOUBT_AFTER: Final = 3
"""How many failures in a row, with no success between, put a store in doubt."""

_LATE: Final = (
    "The request's deadline passed while the store was being asked, so its answer was not "
    "waited for."
)
"""What is said of a store call that its request's own deadline stopped."""

_FIRST_REST: Final = 1 / 32
"""The share of the cooldown a store is left alone for at first."""


class LeftAlone(Exception):  # noqa: N818 - a signal to the guard, never raised to a caller
    """The store was not tried, because it is in doubt and this request is not finding out.

    It carries the failure that was last seen of the store.
    """

    def __init__(self, failure: Exception) -> None:
        super().__init__()
        self.failure = failure


@final
class Timed:
    """How long one call to a store took, for whoever tells of it."""

    __slots__ = ("seconds",)

    def __init__(self) -> None:
        self.seconds: float | None = None


@final
class Watched:
    """One store, a limit on how long it may take, and the memory of how it has been doing.

    Three failures in a row, with no success between them, put a store in
    doubt. One request at a time then finds out whether it works, and the
    others do not go near it. A request that finds it still failing starts a
    rest: short at first, twice as long after each further one, and never
    longer than the cooldown. Any call that succeeds clears all of this.

    So an error or two cost only the requests they happened to, a store that
    is down is asked once in a while and not by everyone, and a store that is
    back is found out about quickly.
    """

    def __init__(  # noqa: PLR0913 - one private constructor carrying a store's settings
        self,
        store: LimiterStore,
        *,
        timeout: float | None,
        cooldown: float | None,
        clock: Clock | None,
        late: Callable[[Exception, float], None],
        in_line: Callable[[float, float | None], None],
    ) -> None:
        self._store = store
        self._late = late
        self._in_line = in_line
        self._turn = store.turn if isinstance(store, QueueingStore) else None
        # A memory store answers without waiting for anything, so there is
        # nothing to time, and no need for asyncio at all.
        self._in_memory = isinstance(store, MemoryStore)
        self.timed: Final = not self._in_memory
        self._timeout = None if self._in_memory else timeout
        self._cooldown = cooldown or 0.0  # zero: the store is never left alone
        # A request that is finding out has come back by then, unless its
        # call was never going to end.
        self._claim_lasts = (self._timeout or 0.0) + self._cooldown
        self._clock = clock
        self._failure: Exception | None = None
        self._failures = 0
        self._finder: object | None = None
        self._claimed_at = 0.0
        self._rest = 0.0
        self._rested_at = 0.0

    async def apply(
        self,
        buckets: Sequence[Bucket],
        *,
        cost: int,
        force: bool,
        now: float | None,
        timed: Timed,
    ) -> list[Decision]:
        """Call the store, unless it should be left alone, and remember how it went.

        Args:
            buckets: What to count against.
            cost: How much to count.
            force: Whether to count it even if it does not fit.
            now: The time to count at, or `None` for the store's own.
            timed: Where to note how long the call took, if the store is
                one that can be waited on.

        Raises:
            LeftAlone: If the store was not tried.
            Exception: Whatever the store raised, or `TimeoutError`.
        """
        if self._turn is None:
            return await self._count(
                self._store, buckets, cost=cost, force=force, now=now, timed=timed
            )
        self._claim(only_look=True)  # no point in joining the line for a store left alone
        # Waiting in line is not the store taking long. It is not cut short and not
        # held against the store: let through uncounted, a burst would only have to be
        # large to get past a limit. A long wait is said, and a request's own deadline
        # is what bounds it. What is known about the store may have changed by the
        # time the wait is over.
        asked = time.monotonic()
        in_line = True
        try:
            async with self._turn(buckets) as ready:
                in_line = False
                waited = time.monotonic() - asked
                decisions = await self._count(
                    ready, buckets, cost=cost, force=force, now=now, timed=timed, waited=waited
                )
        except asyncio.CancelledError:
            stopped = given() if in_line else None
            if stopped is not None:
                # Its deadline passed before its turn came. Where the line had the
                # time, that is the line's doing, and is said, or a request answered
                # 504 here has no reason anywhere.
                gave, ago = stopped
                self._stopped(gave, 0.0, time.monotonic() - asked - ago, None)
            raise
        if self._timeout is not None and waited > self._timeout:
            # Said once the store has answered, when it is true that it answers. And
            # once the place at the store is given up: whoever is next in line is not
            # kept waiting for a line of the log to be written.
            self._in_line(waited, self._timeout)
        return decisions

    async def _count(  # noqa: PLR0913 - the store's own arguments, and how long the line was
        self,
        store: LimiterStore,
        buckets: Sequence[Bucket],
        *,
        cost: int,
        force: bool,
        now: float | None,
        timed: Timed,
        waited: float = 0.0,
    ) -> list[Decision]:
        finder = self._claim()
        # A store that can be waited on is timed, to know how much of a request's
        # time it had if the request's own deadline stops the call.
        begun = 0.0 if self._in_memory else time.monotonic()
        try:
            if self._timeout is None or not can_time():
                decisions = await store.apply(buckets, cost=cost, force=force, now=now)
            else:
                decisions = await within(
                    self._timeout, lambda: store.apply(buckets, cost=cost, force=force, now=now)
                )
        except Exception as error:
            self._failed(error, finder)
            raise
        except asyncio.CancelledError:
            stopped = given()
            if stopped is not None:
                gave, ago = stopped
                # What a call takes to let go once it is stopped, closing a connection
                # for one, comes after the deadline: it is not time the request gave
                # the store to answer in.
                self._stopped(gave, time.monotonic() - begun - ago, waited, finder)
            raise
        else:
            self._worked()
            return decisions
        finally:
            if not self._in_memory:
                timed.seconds = time.monotonic() - begun
            # Also when the request was cancelled for any other reason, which says
            # nothing about the store: the next request finds out instead.
            if self._finder is finder:
                self._finder = None

    def _stopped(
        self, had: float, at_the_store: float, waited: float, finder: object | None
    ) -> None:
        """Note a call that its request's own deadline stopped.

        That is the store taking longer than the request had, and counts as a
        timeout would, or a store that has hung is never left alone where
        deadlines are the shorter. But only where the store had at least half
        of the request's time. A request that spent its time in line for the
        store, or on work of its own, and was stopped a moment into its call,
        says nothing about the store: held against it, a burst behind a store
        that is answering would look like an outage.

        Where it was the line that took at least half of the time, that is
        said. Where it was the request's own work, there is nothing to say of
        the store or of its line: a request that came with no time left, to a
        store nobody was waiting for, waited a moment for its turn all the same.

        Args:
            had: How many seconds the request's deadline gave it.
            at_the_store: How many of them the call to the store had.
            waited: How many it stood in line for the store before that.
            finder: What marks the request as the one finding out, if it is.
        """
        if at_the_store >= had / 2:
            late = TimeoutError(_LATE)
            self._failed(late, finder)
            self._late(late, at_the_store)
        elif waited >= had / 2:
            self._in_line(waited, None)

    def _claim(self, *, only_look: bool = False) -> object | None:
        """Decide whether this request may try the store, and whether it is the one finding out.

        Returns:
            What marks this request as the one finding out, or `None` if the
            store is not in doubt.

        Raises:
            LeftAlone: If the store is in doubt, and is resting or has
                another request finding out.
        """
        if not self._cooldown or self._failures < _DOUBT_AFTER:
            return None
        now = self._time()
        # A rest or a claim that began in the future can only mean the clock
        # was set back. Either counts as over, or it could last as long as
        # the correction.
        resting = 0 <= now - self._rested_at < self._rest
        claimed = self._finder is not None and 0 <= now - self._claimed_at < self._claim_lasts
        if resting or claimed:
            # In doubt, so it has failed, and this is the last it raised.
            raise LeftAlone(cast("Exception", self._failure))
        if only_look:
            return None
        self._finder, self._claimed_at = object(), now
        return self._finder

    def _failed(self, error: Exception, finder: object | None) -> None:
        self._failure = error
        self._failures += 1
        # Only the request that is finding out starts a rest. Not one whose
        # claim has lapsed, and not one that was overtaken by a success.
        if finder is not None and self._finder is finder:
            self._rest = min(self._cooldown, max(2 * self._rest, self._cooldown * _FIRST_REST))
            self._rested_at = self._time()

    def _worked(self) -> None:
        if self._failures:
            self._failure, self._failures, self._finder = None, 0, None
            self._rest = 0.0

    def _time(self) -> float:
        return time.monotonic() if self._clock is None else self._clock.now()
