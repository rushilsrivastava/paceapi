"""The store call, guarded, so that a store in trouble costs a request little."""

import asyncio
import functools
import time
from collections.abc import Callable, Sequence
from typing import Final, final

from paceapi._deadlines import passed
from paceapi.clock import Clock
from paceapi.errors import StoreUnavailableError
from paceapi.observe import StoreErrorEvent, StoreErrorOutcome, StoreErrorPolicy
from paceapi.ratelimit._options import seconds
from paceapi.ratelimit._reporting import Reporter
from paceapi.ratelimit._timing import can_time, within
from paceapi.rates import Rate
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

_NOTE: Final = "The first store had failed just before"


def open_decision(rate: Rate) -> Decision:
    """The decision that lets a request through without having counted it."""
    return Decision(allowed=True, rate=rate, remaining=rate.limit, reset_after=0.0, retry_after=0.0)


class _LeftAlone(Exception):  # noqa: N818 - a signal between two classes here, never raised to a caller
    """The store was not tried, because it is in doubt and this request is not finding out."""

    def __init__(self, failure: Exception | None) -> None:
        super().__init__()
        self.failure = failure


@final
class _Watched:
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

    def __init__(
        self,
        store: LimiterStore,
        *,
        timeout: float | None,
        cooldown: float | None,
        clock: Clock | None,
        late: Callable[[Exception], None],
    ) -> None:
        self._store = store
        self._late = late
        self._turn = store.turn if isinstance(store, QueueingStore) else None
        # A memory store answers without waiting for anything, so there is
        # nothing to time, and no need for asyncio at all.
        self._timeout = None if isinstance(store, MemoryStore) else timeout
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
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision]:
        """Call the store, unless it should be left alone, and remember how it went.

        Raises:
            _LeftAlone: If the store was not tried.
            Exception: Whatever the store raised, or `TimeoutError`.
        """
        if self._turn is None:
            return await self._count(self._store, buckets, cost=cost, force=force, now=now)
        self._claim(only_look=True)  # no point in joining the line for a store left alone
        # Waiting in line is not the store taking long. It is not timed and
        # not held against the store, and what is known about the store may
        # have changed by the time the wait is over.
        async with self._turn(buckets) as ready:
            return await self._count(ready, buckets, cost=cost, force=force, now=now)

    async def _count(
        self,
        store: LimiterStore,
        buckets: Sequence[Bucket],
        *,
        cost: int,
        force: bool,
        now: float | None,
    ) -> list[Decision]:
        finder = self._claim()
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
            if passed():
                # Stopped by its own deadline, which is the store taking longer than
                # the request had. It counts as a timeout would, or a store that has
                # hung is never left alone where deadlines are the shorter.
                late = TimeoutError(_LATE)
                self._failed(late, finder)
                self._late(late)
            raise
        else:
            self._worked()
            return decisions
        finally:
            # Also when the request was cancelled for any other reason, which says
            # nothing about the store: the next request finds out instead.
            if self._finder is finder:
                self._finder = None

    def _claim(self, *, only_look: bool = False) -> object | None:
        """Decide whether this request may try the store, and whether it is the one finding out.

        Returns:
            What marks this request as the one finding out, or `None` if the
            store is not in doubt.

        Raises:
            _LeftAlone: If the store is in doubt, and is resting or has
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
            raise _LeftAlone(self._failure)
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


@final
class Guard:
    """Calls a store for a limiter, and decides what a failure means.

    Args:
        store: The store that counts.
        fallback: A store to count in while the first is failing, or `None`.
        timeout: The longest one call may take, in seconds, or `None` to wait.
        cooldown: The longest a store that keeps failing is left alone
            between two attempts, in seconds, or `None` to try it on every
            request.
        clock: Where the time for a rest comes from. `None` uses a clock
            that only moves forward.
        on_error: What to answer when nothing could count.
        report: Where failures and recoveries are logged.
        tell: Passes a store error on to the limiter's observers.
    """

    def __init__(  # noqa: PLR0913 - one private constructor carrying a limiter's settings
        self,
        store: LimiterStore,
        *,
        fallback: LimiterStore | None,
        timeout: float | None,
        cooldown: float | None,
        clock: Clock | None,
        on_error: StoreErrorPolicy,
        report: Reporter,
        tell: Callable[[StoreErrorEvent], None],
    ) -> None:
        limits = {
            "timeout": seconds("store_timeout", timeout),
            "cooldown": seconds("store_cooldown", cooldown),
        }
        late = self._stopped
        self._first = _Watched(
            store, clock=clock, late=functools.partial(late, fallback=False), **limits
        )
        self._second = (
            None
            if fallback is None
            else _Watched(
                fallback, clock=clock, late=functools.partial(late, fallback=True), **limits
            )
        )
        self._on_error: StoreErrorPolicy = on_error
        self._report = report
        self._tell = tell

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision] | Decision:
        """Count a cost, or say what to do because it could not be counted.

        Returns:
            A store's decisions, one per bucket. Or a single decision, made
            up to suit the policy, when no store could count.
        """
        # What each store raised on this request, and what was already known
        # about the first of the stores that this request left alone.
        raised: list[Exception | None] = [None, None]
        known: Exception | None = None
        for index, store in enumerate((self._first, self._second)):
            if store is None:
                break
            try:
                decisions = await store.apply(buckets, cost=cost, force=force, now=now)
            except _LeftAlone as skipped:
                known = known or skipped.failure
            except Exception as error:  # noqa: BLE001 - any store failure follows the policy
                raised[index] = error
            else:
                if index == 0:
                    self._report.store_worked()
                elif raised[0] is not None:
                    self._heard(raised[0], "fallback", fallback=False)
                return decisions
        for index, failure in enumerate(raised):
            if failure is not None:
                self._heard(failure, self._on_error, fallback=index == 1)
        return self._instead(raised, known, buckets[0].rate)

    def _stopped(self, error: Exception, *, fallback: bool) -> None:
        """Tell the observers and the log of a request whose deadline passed at a store."""
        self._tell(StoreErrorEvent(error, "raise"))
        self._report.store_failed(error, doing="stopped by their deadline", fallback=fallback)

    def _heard(self, error: Exception, outcome: StoreErrorOutcome, *, fallback: bool) -> None:
        """Tell the observers and the log about a failure, and what was done about it."""
        self._tell(StoreErrorEvent(error, outcome))
        doing = {"allow": "allowed", "deny": "denied", "fallback": "counted by the fallback store"}
        if outcome in doing:
            self._report.store_failed(error, doing=doing[outcome], fallback=fallback)

    def _instead(
        self, raised: Sequence[Exception | None], known: Exception | None, rate: Rate
    ) -> Decision:
        """The answer for a request that no store could count."""
        if self._on_error == "deny":
            return Decision(allowed=False, rate=rate, remaining=0, reset_after=1.0, retry_after=1.0)
        if self._on_error == "allow":
            return open_decision(rate)
        first, second = raised
        if second is not None:
            notes: Sequence[str] = getattr(second, "__notes__", ())
            # A store may raise one exception object again and again.
            if first is not None and not any(note.startswith(_NOTE) for note in notes):
                second.add_note(f"{_NOTE}, with {first!r}.")
            raise second
        if first is not None:
            raise first
        # Nothing was tried, so there is nothing of this request's to raise.
        # The stored failure is not raised again: every raise would add this
        # request's frames to its traceback, for as long as the outage lasts.
        msg = (
            "The rate-limit store kept failing and is being left alone for a moment, "
            "so this request was not counted."
        )
        raise StoreUnavailableError(msg) from known
