"""The store call, guarded, so that a store in trouble costs a request little."""

import asyncio
import functools
from collections.abc import Callable, Sequence
from typing import Final, final

from paceapi.clock import Clock
from paceapi.errors import StoreUnavailableError
from paceapi.observe import StoreErrorEvent, StoreErrorOutcome, StoreErrorPolicy
from paceapi.ratelimit._options import seconds
from paceapi.ratelimit._reporting import Reporter
from paceapi.ratelimit._watched import LeftAlone, Watched
from paceapi.rates import Rate
from paceapi.stores.limiting import Bucket, Decision, LimiterStore

_NOTE: Final = "The first store had failed just before"


def open_decision(rate: Rate) -> Decision:
    """The decision that lets a request through without having counted it."""
    return Decision(allowed=True, rate=rate, remaining=rate.limit, reset_after=0.0, retry_after=0.0)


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
        late, in_line = self._stopped, report.waited_in_line
        self._first = Watched(
            store,
            clock=clock,
            late=functools.partial(late, fallback=False),
            in_line=in_line,
            **limits,
        )
        self._second = (
            None
            if fallback is None
            else Watched(
                fallback,
                clock=clock,
                late=functools.partial(late, fallback=True),
                in_line=in_line,
                **limits,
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
            except LeftAlone as skipped:
                known = known or skipped.failure
            except Exception as error:  # noqa: BLE001 - any store failure follows the policy
                raised[index] = error
            except asyncio.CancelledError:
                self._cut_short(raised[0])
                raise
            else:
                if index == 0:
                    self._report.store_worked()
                elif raised[0] is not None:
                    self._heard(raised[0], "fallback", fallback=False)
                return decisions
        self._heard_each(raised)
        return self._instead(raised, known, buckets[0].rate)

    def _heard_each(self, raised: Sequence[Exception | None]) -> None:
        """Tell what each store raised, for a request the policy then answers."""
        for index, failure in enumerate(raised):
            if failure is not None:
                self._heard(failure, self._on_error, fallback=index == 1)

    def _cut_short(self, first: Exception | None) -> None:
        """Tell what the first store raised, for a request cancelled at the fallback.

        The request goes no further, so nothing is done about the failure. It
        is still told, or nobody would hear why the fallback was asked at all.
        """
        if first is not None:
            self._heard(first, "raise", fallback=False)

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
