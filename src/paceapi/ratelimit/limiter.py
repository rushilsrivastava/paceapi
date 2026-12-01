"""The limiter: turns keys and rates into one decision."""

import hashlib
import inspect
from collections.abc import Awaitable, Callable, Generator, Sequence
from contextlib import contextmanager
from typing import Final, Literal, final
from urllib.parse import quote

from paceapi.clock import Clock
from paceapi.keys import Key
from paceapi.observe import DecisionEvent, Observer, StoreErrorPolicy
from paceapi.ratelimit._guard import Guard, open_decision
from paceapi.ratelimit._reporting import Reporter
from paceapi.ratelimit.algorithms import SlidingWindow
from paceapi.ratelimit.headers import X_RATE_LIMIT, HeaderStyle
from paceapi.rates import Rate, RateLike, as_rate
from paceapi.stores.limiting import Algorithm, Bucket, Decision, LimiterStore
from paceapi.stores.memory import MemoryStore

type RateLimitDependency = Callable[..., Awaitable[Decision]]
"""What `Limiter.limit()` returns: something to wrap in FastAPI's `Depends`."""

type RateSource = (
    Callable[..., RateLike | Sequence[RateLike]]
    | Callable[..., Awaitable[RateLike | Sequence[RateLike]]]
)
"""A dependency that returns the rate, or rates, for the request at hand."""

type CostSource = Callable[..., int] | Callable[..., Awaitable[int]]
"""A dependency that returns what the request at hand costs."""

type MissingKeyPolicy = Literal["error", "skip"]
"""What a limit does when its key returns `None`: fail loudly, or not apply."""

_POLICIES: Final[frozenset[str]] = frozenset({"allow", "deny", "raise"})

_LONGEST_PART: Final = 128
"""Key parts longer than this many characters are stored as a digest instead."""


@final
class Limiter:
    """Decide whether something may happen, given how often it already has.

    A limiter counts costs against rates. Each combination of scope, key and
    rate is its own bucket:

    ```python
    limiter = Limiter()
    decision = await limiter.hit("user:42", "100/minute")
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
        enabled: Whether to limit at all. When false every call is allowed
            and the store is never touched.
        on_store_error: What to do when the store fails: `"allow"` the
            request, `"deny"` it, or `"raise"` the store's error. With
            `"allow"` and `"deny"` the failure is logged on the `paceapi`
            logger, at most once a minute while it lasts, and once more when
            the store has recovered.
        store_timeout: The longest one call to the store may take, in
            seconds. A call that takes longer is given up on and counts as
            a failure. `None` waits for as long as the store takes.
        store_cooldown: How long a store that has just failed is left
            alone, in seconds. Requests in that time follow
            `on_store_error` without waiting on a store that is down, and
            then one request at a time finds out whether it is back. `None`
            tries the store on every request.
        observers: Told about every decision and every store failure. Their
            methods are called synchronously. An observer that raises is
            logged, at most once a minute, and otherwise ignored.
        headers: How web integrations describe a decision in response
            headers. `None` sends none, apart from `Retry-After` on a denial.

    Raises:
        TypeError: If `store` or `algorithm` is a class instead of an
            instance, or an observer's methods are async.
        ValueError: If `on_store_error` is not one of the three policies.

    Attributes:
        enabled: Whether the limiter is limiting. It can be changed at any time.
        headers: The header style web integrations use, or `None`.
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
        headers: HeaderStyle | None = X_RATE_LIMIT,
        store_timeout: float | None = 1.0,
        store_cooldown: float | None = 1.0,
    ) -> None:
        _check_options(store, algorithm, on_store_error, observers)
        self.enabled: bool = enabled
        self.headers: Final[HeaderStyle | None] = headers
        self._report = Reporter()
        self._algorithm: Algorithm = SlidingWindow() if algorithm is None else algorithm
        self._clock = clock
        self._prefix = _part(prefix)
        self._observers = tuple(observers)
        self._guard = Guard(
            MemoryStore() if store is None else store,
            timeout=store_timeout,
            cooldown=store_cooldown,
            clock=clock,
            on_error=on_store_error,
            report=self._report,
            tell=lambda event: self._tell(lambda observer: observer.on_store_error(event)),
        )

    async def hit(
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
            TypeError: If no rate is given, or the key or scope is not a string.
            ValueError: If the cost is negative.
            InvalidRateError: If a rate given as text cannot be read.
        """
        if not rates:
            msg = "hit() needs at least one rate, such as '100/minute'."
            raise TypeError(msg)
        if cost < 0:
            msg = f"cost must not be negative; got {cost!r}."
            raise ValueError(msg)
        _check_text(key=key, scope=scope)
        distinct = tuple(dict.fromkeys(as_rate(rate) for rate in rates))
        if not self.enabled:
            return open_decision(distinct[0])

        buckets = [
            Bucket(self._bucket_key(scope, key, rate), self._algorithm, rate) for rate in distinct
        ]
        now = None if self._clock is None else self._clock.now()
        counted = await self._guard.apply(buckets, cost=cost, force=force, now=now)
        if isinstance(counted, Decision):  # the store failed, and this is the policy's answer
            return counted
        decision = _combine(counted)
        event = DecisionEvent(key, scope, cost, decision)
        self._tell(lambda observer: observer.on_decision(event))
        return decision

    def limit(
        self,
        *rates: RateLike | RateSource,
        key: Key | None = None,
        cost: int | CostSource = 1,
        scope: str | None = None,
        on_missing_key: MissingKeyPolicy = "error",
    ) -> RateLimitDependency:
        """Make a rate limit to attach to FastAPI routes with `Depends`.

        ```python
        @app.get("/search", dependencies=[Depends(limiter.limit("10/second"))])
        async def search(q: str) -> list[str]: ...
        ```

        The same limit can go on a router or on the whole app through their
        `dependencies`. A request over the limit gets a 429 with `Retry-After`;
        the rest carry headers saying how much is left.

        Args:
            *rates: The rates to enforce, as [`Rate`][paceapi.rates.Rate]
                objects or text such as `"100/minute"`. At least one. Or a
                single dependency that returns the rate, or rates, for each
                request, which is how different plans get different limits.
            key: Who each request is counted against. It is resolved as a
                FastAPI dependency, so it can depend on your own, such as the
                current user. Write it with `async def` unless it blocks.
                Defaults to [`client_ip`][paceapi.keys.client_ip].
            cost: How much each request counts for, or a dependency that
                returns it.
            scope: By default each route is a scope of its own and keeps
                its own bucket. Give a scope to share one bucket across every
                route the limit is attached to.
            on_missing_key: What to do when the key returns `None` or
                an empty string.
                `"error"` fails the request with
                [`MissingKeyError`][paceapi.errors.MissingKeyError], so a key
                that silently names nobody cannot switch a limit off.
                `"skip"` means the limit does not apply to that request.

        Returns:
            A dependency. It resolves to the
            [`Decision`][paceapi.stores.limiting.Decision], if an endpoint
            wants to read it.

        Raises:
            TypeError: If no rate is given, an argument is of the wrong
                kind, a rate dependency is mixed with other rates, or a
                dependency takes a parameter that has no type.
            ValueError: If the cost is negative or could never fit the
                rates, the scope is empty, or `on_missing_key` is not a
                known policy.
            InvalidRateError: If a rate given as text cannot be read.
            ImportError: If FastAPI is not installed.
        """
        from paceapi.integrations.fastapi import rate_limit  # noqa: PLC0415 - only this needs FastAPI

        return rate_limit(
            self, rates, key=key, cost=cost, scope=scope, on_missing_key=on_missing_key
        )

    @contextmanager
    def disabled(self) -> Generator[None, None, None]:
        """Switch limiting off for the length of a `with` block.

        Meant for tests that are not about rate limits. The earlier setting
        is restored afterwards, even if the block raises.
        """
        before = self.enabled
        self.enabled = False
        try:
            yield
        finally:
            self.enabled = before

    def _tell(self, send: Callable[[Observer], None]) -> None:
        for observer in self._observers:
            try:
                send(observer)
            except Exception as error:  # noqa: BLE001 - an observer must never break a request
                self._report.observer_failed(error)

    def _bucket_key(self, scope: str, key: str, rate: Rate) -> str:
        # The braces are a hash tag: a Redis cluster picks the slot from what is
        # inside them alone, so every rate of one call lands in the same slot
        # and one script can update them together. The parts are encoded, so
        # they hold no braces of their own.
        caller = f"{{{_part(scope)}:{_part(key)}}}"
        return f"{self._prefix}:{caller}:{rate}:{self._algorithm.name}"


def _check_options(
    store: object, algorithm: object, on_store_error: str, observers: Sequence[Observer]
) -> None:
    """Refuse configuration that could only fail, or fail silently, at request time.

    The arguments are typed loosely on purpose: this guards callers the type
    checker never saw.
    """
    for name, value in (("store", store), ("algorithm", algorithm)):
        if isinstance(value, type):
            msg = f"{name} must be an instance, not a class; write {value.__name__}()."
            raise TypeError(msg)
    if on_store_error not in _POLICIES:
        msg = f"on_store_error must be 'allow', 'deny' or 'raise', not {on_store_error!r}."
        raise ValueError(msg)
    for observer in observers:
        for method in (observer.on_decision, observer.on_store_error):
            if inspect.iscoroutinefunction(method):
                owner = type(observer).__name__
                msg = (
                    f"{owner}.{method.__name__} is async, but observers are called "
                    "synchronously and would never run. Make it a plain method."
                )
                raise TypeError(msg)


def _check_text(**parts: object) -> None:
    """Make sure the key and scope are strings, and say so plainly if not."""
    for name, value in parts.items():
        if not isinstance(value, str):
            msg = (
                f"{name} must be a string, not {type(value).__name__}; "
                "convert it first, for example with str()."
            )
            raise TypeError(msg)


def _part(text: str) -> str:
    """Make one part of a storage key.

    Percent-encoding leaves no ":" inside a part, so two parts can never run
    together. A part that is long once encoded is replaced by a digest, so a
    caller who controls the key cannot make the store hold arbitrarily large
    strings. The "#" that marks a digest never appears in an encoded part.
    """
    encoded = quote(text, safe="", errors="surrogatepass")
    if len(encoded) > _LONGEST_PART:
        return "#" + hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()
    return encoded


def _combine(decisions: Sequence[Decision]) -> Decision:
    """Reduce one decision per rate to the one the caller should act on."""
    denied = [decision for decision in decisions if not decision.allowed]
    if denied:
        return max(denied, key=lambda decision: decision.retry_after)
    return min(decisions, key=lambda decision: decision.remaining)
