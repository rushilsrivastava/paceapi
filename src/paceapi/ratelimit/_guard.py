"""The store call, guarded, so that a store in trouble costs a request little."""

import asyncio
from collections.abc import Callable, Sequence
from typing import final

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

    Args:
        store: The store that counts.
        timeout: The longest one call may take, in seconds, or `None` to wait.
        on_error: What to answer when nothing could count.
        report: Where failures and recoveries are logged.
        tell: Passes a store error on to the limiter's observers.
    """

    def __init__(
        self,
        store: LimiterStore,
        *,
        timeout: float | None,
        on_error: StoreErrorPolicy,
        report: Reporter,
        tell: Callable[[StoreErrorEvent], None],
    ) -> None:
        self._store = store
        self._timeout = _seconds("store_timeout", timeout)
        self._on_error: StoreErrorPolicy = on_error
        self._report = report
        self._tell = tell

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision] | Decision:
        """Count a cost, or say what to do because it could not be counted.

        Returns:
            The store's decisions, one per bucket. Or a single decision, made
            up to suit the policy, when the store failed.
        """
        try:
            async with asyncio.timeout(self._timeout):
                decisions = await self._store.apply(buckets, cost=cost, force=force, now=now)
        except Exception as error:  # noqa: BLE001 - any store failure follows the configured policy
            return self._failed(error, buckets[0].rate)
        self._report.store_worked()
        return decisions

    def _failed(self, error: Exception, rate: Rate) -> Decision:
        self._tell(StoreErrorEvent(error, self._on_error))
        if self._on_error == "raise":
            raise error
        if self._on_error == "deny":
            self._report.store_failed(error, doing="denied")
            return Decision(allowed=False, rate=rate, remaining=0, reset_after=1.0, retry_after=1.0)
        self._report.store_failed(error, doing="allowed")
        return open_decision(rate)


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
