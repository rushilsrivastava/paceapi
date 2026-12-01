"""The limiter: turns keys and rates into one decision."""

import logging
from collections.abc import Callable, Sequence
from typing import final
from urllib.parse import quote

from paceapi.clock import Clock
from paceapi.observe import DecisionEvent, Observer, StoreErrorEvent, StoreErrorPolicy
from paceapi.ratelimit.algorithms import SlidingWindow
from paceapi.rates import Rate, RateLike, as_rate
from paceapi.stores.limiting import Algorithm, Bucket, Decision, LimiterStore
from paceapi.stores.memory import MemoryStore

_logger = logging.getLogger("paceapi")


@final
class Limiter:
    """Decide whether something may happen, given how often it already has.

    A limiter counts costs against rates. Each combination of scope, key and
    rate is its own bucket:

    ```python
    limiter = Limiter()
    decision = await limiter.check("user:42", "100/minute")
    if not decision.allowed:
        ...  # turn the request away for decision.retry_after seconds
    ```

    Args:
        store: Where counts are kept. Defaults to a new
            [`MemoryStore`][paceapi.stores.memory.MemoryStore].
        algorithm: How counts turn into decisions. Defaults to
            [`SlidingWindow`][paceapi.ratelimit.algorithms.SlidingWindow].
        clock: Where the time comes from. By default the store uses its own.
        prefix: The first part of every storage key, to keep this limiter's
            keys apart from anything else in the same store.
        enabled: Whether to limit at all. When false every check is allowed
            and the store is never touched.
        on_store_error: What to do when the store fails: `"allow"` the
            request, `"deny"` it, or `"raise"` the store's error. With
            `"allow"` and `"deny"` the failure is logged once on the `paceapi`
            logger, and again when the store recovers.
        observers: Told about every decision and every store failure. An
            observer that raises is logged and otherwise ignored.

    Raises:
        TypeError: If `store` or `algorithm` is a class instead of an instance.

    Attributes:
        enabled: Whether the limiter is limiting. It can be changed at any time.
    """

    def __init__(  # noqa: PLR0913 - each option is independent and keyword-only
        self,
        store: LimiterStore | None = None,
        *,
        algorithm: Algorithm | None = None,
        clock: Clock | None = None,
        prefix: str = "pace",
        enabled: bool = True,
        on_store_error: StoreErrorPolicy = "allow",
        observers: Sequence[Observer] = (),
    ) -> None:
        # Typed as plain objects, because this guards callers the type checker never saw.
        given: tuple[tuple[str, object], ...] = (("store", store), ("algorithm", algorithm))
        for name, value in given:
            if isinstance(value, type):
                msg = f"{name} must be an instance, not a class; write {value.__name__}()."
                raise TypeError(msg)
        self.enabled = enabled
        self._store_is_down = False
        self._store: LimiterStore = MemoryStore() if store is None else store
        self._algorithm: Algorithm = SlidingWindow() if algorithm is None else algorithm
        self._clock = clock
        self._prefix = quote(prefix, safe="")
        self._on_store_error: StoreErrorPolicy = on_store_error
        self._observers = tuple(observers)

    async def check(
        self, key: str, *rates: RateLike, cost: int = 1, scope: str = "", force: bool = False
    ) -> Decision:
        """Count a cost against one or more rates and say whether it fits.

        The cost has to fit every rate. If it does not fit one of them it is
        counted against none.

        Args:
            key: Who is being limited, such as a user id or an IP address.
            *rates: The rates to enforce, as [`Rate`][paceapi.rates.Rate]
                objects or text such as `"100/minute"`. At least one.
            cost: How much this counts for. Zero looks without counting.
            scope: What is being limited, such as a route. Each scope keeps
                its own counts for the same key.
            force: Count the cost even if it does not fit. Use it for costs
                that are only known after the work is done.

        Returns:
            The decision. With several rates it is the one that denied with
            the longest wait, or else the one with the least remaining.

        Raises:
            TypeError: If no rate is given.
            ValueError: If the cost is negative.
            InvalidRateError: If a rate given as text cannot be read.
        """
        if not rates:
            msg = "check() needs at least one rate, such as '100/minute'."
            raise TypeError(msg)
        if cost < 0:
            msg = f"cost must not be negative; got {cost!r}."
            raise ValueError(msg)
        distinct = tuple(dict.fromkeys(as_rate(rate) for rate in rates))
        if not self.enabled:
            return _open(distinct[0])

        buckets = [
            Bucket(self._bucket_key(scope, key, rate), self._algorithm, rate) for rate in distinct
        ]
        now = None if self._clock is None else self._clock.now()
        try:
            decisions = await self._store.apply(buckets, cost=cost, force=force, now=now)
        except Exception as error:  # noqa: BLE001 - any store failure follows the configured policy
            return self._store_failed(error, distinct[0])

        if self._store_is_down:
            self._store_is_down = False
            _logger.info("The rate-limit store has recovered.")
        decision = _combine(decisions)
        event = DecisionEvent(key, scope, cost, decision)
        self._tell(lambda observer: observer.on_decision(event))
        return decision

    def _tell(self, send: Callable[[Observer], None]) -> None:
        for observer in self._observers:
            try:
                send(observer)
            except Exception:
                _logger.exception("An observer raised; the request carries on without it.")

    def _bucket_key(self, scope: str, key: str, rate: Rate) -> str:
        # Percent-encoding leaves no ":" inside a part, so parts cannot run together.
        parts = (self._prefix, quote(scope, safe=""), quote(key, safe=""), str(rate))
        return ":".join((*parts, self._algorithm.name))

    def _store_failed(self, error: Exception, rate: Rate) -> Decision:
        event = StoreErrorEvent(error, self._on_store_error)
        self._tell(lambda observer: observer.on_store_error(event))
        if self._on_store_error == "raise":
            raise error
        if not self._store_is_down:
            # Once per outage, with the traceback: a swallowed error must still be seen.
            self._store_is_down = True
            doing = "allowed" if self._on_store_error == "allow" else "denied"
            _logger.error(
                "The rate-limit store failed; requests are being %s until it recovers.",
                doing,
                exc_info=error,
            )
        if self._on_store_error == "deny":
            return Decision(allowed=False, rate=rate, remaining=0, reset_after=1.0, retry_after=1.0)
        return _open(rate)


def _open(rate: Rate) -> Decision:
    """The decision that lets a request through without having counted it."""
    return Decision(allowed=True, rate=rate, remaining=rate.limit, reset_after=0.0, retry_after=0.0)


def _combine(decisions: Sequence[Decision]) -> Decision:
    """Reduce one decision per rate to the one the caller should act on."""
    denied = [decision for decision in decisions if not decision.allowed]
    if denied:
        return max(denied, key=lambda decision: decision.retry_after)
    return min(decisions, key=lambda decision: decision.remaining)
