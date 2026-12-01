"""The store call, guarded, so that a store in trouble costs a request little."""

import asyncio
import time
from collections.abc import Callable, Sequence
from typing import final

from paceapi.clock import Clock
from paceapi.observe import StoreErrorEvent, StoreErrorPolicy
from paceapi.ratelimit._reporting import Reporter
from paceapi.rates import Rate
from paceapi.stores.limiting import Bucket, Decision, LimiterStore


def open_decision(rate: Rate) -> Decision:
    """The decision that lets a request through without having counted it."""
    return Decision(allowed=True, rate=rate, remaining=rate.limit, reset_after=0.0, retry_after=0.0)


@final
class Guard:
    """Calls a store for a limiter, and decides what a failure means.

    A store that has just failed is left alone for a moment. Without that, a
    server that is down would cost every request a full timeout. When the
    moment is over, one request tries the store while the rest go on skipping
    it, so a store that is still down is asked once and not by everyone.

    Args:
        store: The store that counts.
        timeout: The longest one call may take, in seconds, or `None` to wait.
        cooldown: How long a failed store is left alone, in seconds, or
            `None` to try it on every request.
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
        timeout: float | None,
        cooldown: float | None,
        clock: Clock | None,
        on_error: StoreErrorPolicy,
        report: Reporter,
        tell: Callable[[StoreErrorEvent], None],
    ) -> None:
        self._store = store
        self._timeout = _seconds("store_timeout", timeout)
        self._cooldown = _seconds("store_cooldown", cooldown)
        self._clock = clock
        self._on_error: StoreErrorPolicy = on_error
        self._report = report
        self._tell = tell
        # What the store last failed with, while it is failing, and when it
        # may next be tried.
        self._failure: Exception | None = None
        self._try_again_at = 0.0

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision] | Decision:
        """Count a cost, or say what to do because it could not be counted.

        Returns:
            The store's decisions, one per bucket. Or a single decision, made
            up to suit the policy, when the store failed.
        """
        rate = buckets[0].rate
        resting = self._resting()
        if resting is not None:
            return self._instead(resting, rate)
        try:
            async with asyncio.timeout(self._timeout):
                decisions = await self._store.apply(buckets, cost=cost, force=force, now=now)
        except Exception as error:  # noqa: BLE001 - any store failure follows the configured policy
            self._failure = error
            if self._cooldown is not None:
                self._try_again_at = self._time() + self._cooldown
            self._tell(StoreErrorEvent(error, self._on_error))
            if self._on_error != "raise":
                doing = "denied" if self._on_error == "deny" else "allowed"
                self._report.store_failed(error, doing=doing)
            return self._instead(error, rate)
        self._failure = None
        self._report.store_worked()
        return decisions

    def _resting(self) -> Exception | None:
        """What the store failed with, if it is being left alone right now.

        The request that finds the pause over is the one that tries the
        store. It puts the pause back first, so the requests that arrive
        while it waits for an answer keep skipping.
        """
        if self._failure is None or self._cooldown is None:
            return None
        moment = self._time()
        if moment < self._try_again_at:
            return self._failure
        self._try_again_at = moment + self._cooldown
        return None

    def _instead(self, error: Exception, rate: Rate) -> Decision:
        """The answer for a request that could not be counted."""
        if self._on_error == "raise":
            raise error
        if self._on_error == "deny":
            return Decision(allowed=False, rate=rate, remaining=0, reset_after=1.0, retry_after=1.0)
        return open_decision(rate)

    def _time(self) -> float:
        return time.monotonic() if self._clock is None else self._clock.now()


def _seconds(name: str, value: object) -> float | None:
    """Check a length of time given as an option: positive, or `None` for none.

    The value is typed loosely on purpose: this guards callers the type
    checker never saw.
    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        msg = f"{name} must be a number of seconds or None, not {value!r}."
        raise TypeError(msg)
    if value <= 0:
        msg = f"{name} must be more than zero, or None to turn it off; got {value!r}."
        raise ValueError(msg)
    return float(value)
