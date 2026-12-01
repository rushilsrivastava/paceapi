"""The store call, guarded, so that a store in trouble costs a request little."""

import asyncio
import time
from collections.abc import Callable, Sequence
from typing import final

from paceapi.clock import Clock
from paceapi.errors import StoreUnavailableError
from paceapi.observe import StoreErrorEvent, StoreErrorOutcome, StoreErrorPolicy
from paceapi.ratelimit._options import seconds
from paceapi.ratelimit._reporting import Reporter
from paceapi.rates import Rate
from paceapi.stores.limiting import Bucket, Decision, LimiterStore
from paceapi.stores.memory import MemoryStore


def open_decision(rate: Rate) -> Decision:
    """The decision that lets a request through without having counted it."""
    return Decision(allowed=True, rate=rate, remaining=rate.limit, reset_after=0.0, retry_after=0.0)


class _LeftAlone(Exception):  # noqa: N818 - a signal between two classes here, never raised to a caller
    """The store was not tried, because it is in doubt and someone else is finding out."""

    def __init__(self, failure: Exception) -> None:
        super().__init__()
        self.failure = failure


@final
class _Watched:
    """One store, a limit on how long it may take, and the memory of how it last went.

    One failure only puts a store in doubt. The next request tries it as
    usual, and while that request waits for its answer the others skip the
    store. If the store answers, the doubt is gone, and all it cost was one
    round trip. If it fails again, it is left alone for the cooldown, and
    after that one request at a time finds out whether it is back.

    So a single error cannot switch a store off, and a store that is down is
    asked once in a while and not by everyone.
    """

    def __init__(
        self,
        store: LimiterStore,
        *,
        timeout: float | None,
        cooldown: float | None,
        clock: Clock | None,
    ) -> None:
        self._store = store
        # A memory store answers without waiting for anything, so there is
        # nothing to time, and no need for asyncio at all.
        self._timeout = None if isinstance(store, MemoryStore) else timeout
        self._cooldown = cooldown
        self._clock = clock
        self._failure: Exception | None = None
        self._finding_out = False
        self._rest_until = 0.0

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision]:
        """Call the store, unless it should be left alone, and remember how it went.

        Raises:
            _LeftAlone: If the store was not tried.
            Exception: Whatever the store raised, or `TimeoutError`.
        """
        finding_out = self._claim()
        try:
            if self._timeout is None:
                decisions = await self._store.apply(buckets, cost=cost, force=force, now=now)
            else:
                async with asyncio.timeout(self._timeout):
                    decisions = await self._store.apply(buckets, cost=cost, force=force, now=now)
        except Exception as error:
            self._failure = error
            if finding_out and self._cooldown is not None:
                self._rest_until = self._time() + self._cooldown
            raise
        else:
            self._failure = None
            return decisions
        finally:
            # Also when the request was cancelled, which says nothing about
            # the store: the next request finds out instead.
            if finding_out:
                self._finding_out = False

    def _claim(self) -> bool:
        """Decide whether this request tries the store, and whether it is the one finding out."""
        if self._failure is None or self._cooldown is None:
            return False
        if self._finding_out:
            raise _LeftAlone(self._failure)
        # A rest longer than the cooldown can only mean the clock was set
        # back. It counts as over, or it could last as long as the correction.
        if 0 < self._rest_until - self._time() <= self._cooldown:
            raise _LeftAlone(self._failure)
        self._finding_out = True
        return True

    def _time(self) -> float:
        return time.monotonic() if self._clock is None else self._clock.now()


@final
class Guard:
    """Calls a store for a limiter, and decides what a failure means.

    Args:
        store: The store that counts.
        fallback: A store to count in while the first is failing, or `None`.
        timeout: The longest one call may take, in seconds, or `None` to wait.
        cooldown: How long a store that failed twice running is left alone,
            in seconds, or `None` to try it on every request.
        clock: Where the time for that pause comes from. `None` uses a
            clock that only moves forward.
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
        self._first = _Watched(store, clock=clock, **limits)
        self._second = None if fallback is None else _Watched(fallback, clock=clock, **limits)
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
        # about a store that this request left alone.
        raised: list[Exception | None] = [None, None]
        known: Exception | None = None
        for index, store in enumerate((self._first, self._second)):
            if store is None:
                break
            try:
                decisions = await store.apply(buckets, cost=cost, force=force, now=now)
            except _LeftAlone as skipped:
                known = skipped.failure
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
            if first is not None:
                second.add_note(f"The first store had failed just before, with {first!r}.")
            raise second
        if first is not None:
            raise first
        # Nothing was tried, so there is nothing of this request's to raise.
        # The stored failure is not raised again: every raise would add this
        # request's frames to its traceback, for as long as the outage lasts.
        msg = (
            "The rate-limit store failed a moment ago and is being left alone, "
            "so this request was not counted."
        )
        raise StoreUnavailableError(msg) from known
