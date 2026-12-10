"""The store call, guarded, so that a store in trouble costs a request little."""

import asyncio
import functools
from collections.abc import Callable, Sequence
from typing import Final, final

from paceapi.clock import Clock
from paceapi.errors import StoreUnavailableError
from paceapi.observe import StoreErrorEvent, StoreErrorOutcome
from paceapi.policies import StoreErrorPolicy
from paceapi.ratelimit._options import seconds
from paceapi.ratelimit._reporting import Reporter
from paceapi.ratelimit._watched import LeftAlone, Timed, Watched
from paceapi.rates import Rate
from paceapi.stores.limiting import Bucket, Decision, LimiterStore

_NOTE: Final = "The first store had failed just before"


_NOT_TIMED: Final = (Timed(), Timed())
"""What every request shares where no store is timed: nothing is ever noted in it."""


def open_decision(rate: Rate) -> Decision:
    """The decision that lets a request through without having counted it."""
    return Decision(allowed=True, rate=rate, remaining=rate.limit, reset_after=0.0, retry_after=0.0)


@final
class Uncounted(Decision):
    """The decision for a request that a failed store let through.

    To whoever asked the limiter it is a decision like any other: the
    request may go ahead. Its numbers describe no bucket, since nothing
    was counted, so the web integrations put no rate limit headers on a
    response for it.
    """

    __slots__ = ()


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
        self._limits = {
            "timeout": seconds("store_timeout", timeout),
            "cooldown": seconds("store_cooldown", cooldown),
        }
        self._on_error: StoreErrorPolicy = on_error
        self._report = report
        self._tell = tell
        self._store = store
        self._fallback = fallback
        self.keep_time_by(clock)

    def keep_time_by(self, clock: Clock | None) -> None:
        """Take the time for a rest from another clock, with nothing remembered of a store.

        When a store was last asked is a time on the clock before, which
        says nothing on this one.
        """
        self._clock = clock
        fallback = self._fallback
        self._second = None if fallback is None else self._watched(fallback, fallback=True)
        self.count_in(self._store)

    def count_in(self, store: LimiterStore) -> None:
        """Count in another store from now on, with nothing remembered of the one before.

        The fallback stays, and what is known of it.
        """
        self._first = self._watched(store, fallback=False)
        # Only now: a store that could not be watched is not the one a later clock is given.
        self._store = store
        # A store in memory is not timed, and a request that asks only such stores
        # needs nowhere of its own to note a time.
        self._timed = self._first.timed or (self._second is not None and self._second.timed)

    def _watched(self, store: LimiterStore, *, fallback: bool) -> Watched:
        return Watched(
            store,
            clock=self._clock,
            late=functools.partial(self._stopped, fallback=fallback),
            in_line=self._report.waited_in_line,
            **self._limits,
        )

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> tuple[list[Decision] | Decision, float | None]:
        """Count a cost, or say what to do because it could not be counted.

        Returns:
            A store's decisions, one per bucket, and how many seconds its
            call took if it was timed. Or a single decision, made up to
            suit the policy, when no store could count.
        """
        spent = (Timed(), Timed()) if self._timed else _NOT_TIMED
        # What each store raised on this request, and what was already known
        # of each store that this request left alone.
        raised: list[Exception | None] = [None, None]
        left: list[Exception | None] = [None, None]
        for index, store in enumerate((self._first, self._second)):
            if store is None:
                break
            try:
                decisions = await store.apply(
                    buckets, cost=cost, force=force, now=now, timed=spent[index]
                )
            except LeftAlone as skipped:
                left[index] = skipped.failure
            except Exception as error:  # noqa: BLE001 - any store failure follows the policy
                raised[index] = error
            except asyncio.CancelledError:
                # At the fallback, or there is nothing of the first store's to tell yet.
                # The request goes no further, so nothing is done about what the first
                # store did. It is still told, or nobody would hear why the fallback
                # was asked at all.
                self._did_not_count(0, raised, left, spent, "raise")
                raise
            else:
                if index == 0:
                    self._report.store_worked()
                else:
                    self._did_not_count(0, raised, left, spent, "fallback")
                return decisions, spent[index].seconds
        for index in range(2):  # the policy answers: each store that did not count is told of
            self._did_not_count(index, raised, left, spent, self._on_error)
        return self._instead(raised, left[0] or left[1], buckets[0].rate), None

    def _did_not_count(
        self,
        index: int,
        raised: Sequence[Exception | None],
        left: Sequence[Exception | None],
        spent: Sequence[Timed],
        outcome: StoreErrorOutcome,
    ) -> None:
        """Tell of a store that did not count a request, and what became of the request.

        One that failed when it was asked is told to the log as well. One
        that was left alone is not: the log has heard of the failures that
        put it in doubt, and observers alone are told of each request that
        was answered without it.
        """
        failure, known = raised[index], left[index]
        if failure is not None:
            self._heard(failure, outcome, spent[index].seconds, fallback=index == 1)
        elif known is not None:
            self._tell(StoreErrorEvent(known, outcome, asked=False))

    def _stopped(self, error: Exception, took: float, *, fallback: bool) -> None:
        """Tell the observers and the log of a request whose deadline passed at a store."""
        self._tell(StoreErrorEvent(error, "raise", store_seconds=took))
        self._report.store_failed(
            error, doing="stopped by their deadline", stops=True, fallback=fallback
        )

    def _heard(
        self, error: Exception, outcome: StoreErrorOutcome, took: float | None, *, fallback: bool
    ) -> None:
        """Tell the observers and the log about a failure, and what was done about it."""
        self._tell(StoreErrorEvent(error, outcome, store_seconds=took))
        doing = {"allow": "allowed", "deny": "denied", "fallback": "counted by the fallback store"}
        if outcome in doing:
            self._report.store_failed(
                error, doing=doing[outcome], stops=outcome == "deny", fallback=fallback
            )

    def _instead(
        self, raised: Sequence[Exception | None], known: Exception | None, rate: Rate
    ) -> Decision:
        """The answer for a request that no store could count."""
        if self._on_error == "deny":
            return Decision(allowed=False, rate=rate, remaining=0, reset_after=1.0, retry_after=1.0)
        if self._on_error == "allow":
            return Uncounted(
                allowed=True, rate=rate, remaining=rate.limit, reset_after=0.0, retry_after=0.0
            )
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
