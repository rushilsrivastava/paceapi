"""The limiter: turns keys and rates into one decision."""

from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Generator, Sequence
from contextlib import contextmanager
from typing import Final, final

from starlette.responses import Response

from paceapi.clock import Clock
from paceapi.keys import Key, client_ip
from paceapi.observe import DecisionEvent, LimiterObserver
from paceapi.policies import CountPolicy, MissingKeyPolicy, StoreErrorPolicy
from paceapi.ratelimit._behind import Behind
from paceapi.ratelimit._buckets import combine, part
from paceapi.ratelimit._guard import Guard, open_decision
from paceapi.ratelimit._options import (
    check_kinds,
    check_options,
    check_text,
    scope_text,
    whole_cost,
    yes_or_no,
)
from paceapi.ratelimit._reporting import Reporter
from paceapi.ratelimit._timing import can_time
from paceapi.ratelimit.algorithms import SlidingWindow
from paceapi.ratelimit.headers import HeaderStyle, XRateLimitHeaders
from paceapi.ratelimit.meter import Meter
from paceapi.rates import Rate, RateLike, as_rate
from paceapi.stores.limiting import Algorithm, Bucket, Decision, LimiterStore
from paceapi.stores.memory import MemoryStore

type RateLimitDependency = (
    Callable[..., Awaitable[Decision]] | Callable[..., AsyncIterator[Decision]]
)
"""What `Limiter.limit()` returns: something to wrap in FastAPI's `Depends`."""

type RateSource = (
    Callable[..., RateLike | Sequence[RateLike]]
    | Callable[..., Awaitable[RateLike | Sequence[RateLike]]]
)
"""A dependency that returns the rate, or rates, for the request at hand."""

type CostSource = Callable[..., int] | Callable[..., Awaitable[int]]
"""A dependency that returns what the request at hand costs."""

type MeterDependency = Callable[..., Awaitable[Meter]]
"""What `Limiter.meter()` returns: something to wrap in FastAPI's `Depends`."""

_X_RATE_LIMIT: Final = XRateLimitHeaders()
"""The header style a limiter uses unless it is given another."""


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
        on_store_error: What to do when no store can count: `"allow"` the
            request, `"deny"` it, or `"raise"` the store's error. With
            `"allow"` and `"deny"` the failure is logged on the `paceapi`
            logger, at most once a minute while it lasts, and once more when
            the store has recovered.
        store_timeout: The longest one call to the store may take, in
            seconds. A call that takes longer is given up on and counts as
            a failure. Time spent waiting in line for the store, or with
            the event loop held up, does not count. Opening a connection
            does. `None` waits for as long as the store takes.
        store_cooldown: The longest a store that keeps failing is left
            alone between two attempts, in seconds. After three failures
            in a row, one request at a time finds out whether the store is
            back, and the others do not wait on it. `None` tries the store
            on every request.
        fallback: A second store to count in while the first is failing,
            such as a `MemoryStore()` behind a Redis store. Limits then hold
            for each process until the first store is back. If it fails
            too, `on_store_error` decides.
        observers: Told about every decision and every store failure. Their
            methods are called synchronously. An observer that raises is
            logged, at most once a minute, and otherwise ignored.
        header_style: How web integrations describe a decision in response
            headers. `None` sends none, apart from `Retry-After` on a denial.

    Raises:
        TypeError: If `store`, `fallback` or `algorithm` is a class instead
            of an instance or is not one of its kind at all, `header_style`
            is neither a header style nor `None`, an observer's methods are
            async, a timeout is not a number, or `enabled` is not `True`
            or `False`.
        ValueError: If `on_store_error` is not one of the three policies,
            or a timeout is not more than zero.

    Attributes:
        header_style: The header style web integrations use, or `None`.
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
        observers: Sequence[LimiterObserver] = (),
        header_style: HeaderStyle | None = _X_RATE_LIMIT,
        store_timeout: float | None = 1.0,
        store_cooldown: float | None = 1.0,
        fallback: LimiterStore | None = None,
    ) -> None:
        check_options(store, fallback, algorithm, on_store_error, observers)
        check_kinds(algorithm, header_style)
        self._on = yes_or_no(enabled)
        self._blocks = 0
        self.header_style: Final[HeaderStyle | None] = header_style
        self._report = Reporter()
        self._algorithm: Algorithm = SlidingWindow() if algorithm is None else algorithm
        self._clock = clock
        self._prefix = part(prefix)
        self._observers = tuple(observers)
        # A store in memory answers without waiting, so nothing can come between a
        # count and its answer, and there is nothing to carry through.
        self._waits = not all(
            isinstance(each, MemoryStore) for each in (store, fallback) if each is not None
        )
        self._behind = Behind(self._report.unheard)
        self._guard = Guard(
            MemoryStore() if store is None else store,
            fallback=fallback,
            timeout=store_timeout,
            cooldown=store_cooldown,
            clock=clock,
            on_error=on_store_error,
            report=self._report,
            tell=lambda event: self._tell(lambda observer: observer.on_store_error(event)),
        )

    async def hit(
        self,
        key: str,
        *rates: RateLike,
        cost: int = 1,
        scope: str | None = None,
        force: bool = False,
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
                its own counts for the same key. `None` is no scope.
            force: Count the cost even if it does not fit. Use it for costs
                that are only known after the work is done. Such a cost is
                counted even if whoever is waiting for the answer is
                cancelled meanwhile, as a caller who hangs up on a streamed
                reply does to the task that was about to charge for it.
                From then on `store_timeout` bounds it, and not a deadline
                on the request. If the store fails with nobody left to
                raise that to, it is logged.

        Returns:
            The decision. With several rates it is the one that denied with
            the longest wait, or else the one with the least remaining.

        Raises:
            TypeError: If no rate is given, the key is not a string, the
                scope is neither a string nor `None`, or the cost is not a
                whole number.
            ValueError: If the cost is negative, or the scope is empty.
            InvalidRateError: If a rate given as text cannot be read.
        """
        if not rates:
            msg = "hit() needs at least one rate, such as '100/minute'."
            raise TypeError(msg)
        cost = whole_cost(cost)
        check_text(key=key)
        where = scope_text(scope)
        distinct = tuple(dict.fromkeys(as_rate(rate) for rate in rates))
        if not self.enabled:
            return open_decision(distinct[0])

        buckets = [
            Bucket(self._bucket_key(where, key, rate), self._algorithm, rate) for rate in distinct
        ]
        counting = self._counted(key, scope, buckets, cost=cost, force=force)
        if force and self._waits and can_time():
            # For work already done: counted, whoever stops waiting to hear of it. Where
            # asyncio is not running there is no task to carry it in, and nobody who
            # could be cancelled either.
            return await self._behind.finish(counting)
        return await counting

    async def _counted(
        self, key: str, scope: str | None, buckets: Sequence[Bucket], *, cost: int, force: bool
    ) -> Decision:
        now = None if self._clock is None else self._clock.now()
        counted, seconds = await self._guard.apply(buckets, cost=cost, force=force, now=now)
        if isinstance(counted, Decision):  # the store failed, and this is the policy's answer
            return counted
        decision = combine(counted)
        if self._observers:
            event = DecisionEvent(key, scope, cost, decision, forced=force, store_seconds=seconds)
            self._tell(lambda observer: observer.on_decision(event))
        return decision

    def limit(  # noqa: PLR0913 - each option is independent and keyword-only
        self,
        *rates: RateLike | RateSource,
        key: Key = client_ip,
        cost: int | CostSource = 1,
        scope: str | None = None,
        on_missing_key: MissingKeyPolicy = "raise",
        count: CountPolicy = "all",
        failures: Collection[int] | None = None,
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
            scope: By default each route keeps a bucket of its own. Give a
                scope to share one across every route the limit is on.
            on_missing_key: What to do when the key returns `None` or an
                empty string. `"raise"` fails the request with
                [`MissingKeyError`][paceapi.errors.MissingKeyError], so a key
                that names nobody cannot switch a limit off unnoticed.
                `"skip"` means the limit does not apply to that request.
            count: `"failures"` counts a request only if it ends in an
                error, as a login throttle wants. A caller with no failures
                left is turned away before the endpoint runs.
            failures: The statuses that are failures, such as `{401, 403}`.
                By default any status of 400 or above other than 429.

        Returns:
            A dependency that resolves to the
            [`Decision`][paceapi.stores.limiting.Decision].

        Raises:
            TypeError: If no rate is given, an argument is of the wrong
                kind, a rate dependency is mixed with other rates, or a
                dependency takes a parameter that has no type.
            ValueError: If the cost is negative or could never fit the
                rates, the scope is empty, or an option is not a known one.
            InvalidRateError: If a rate given as text cannot be read.
            ImportError: If FastAPI is not installed.
        """
        from paceapi.integrations.fastapi import rate_limit  # noqa: PLC0415 - only this needs FastAPI

        return rate_limit(
            self,
            rates,
            key=key,
            cost=cost,
            scope=scope,
            on_missing_key=on_missing_key,
            count=count,
            failures=failures,
        )

    def meter(
        self,
        *rates: RateLike | RateSource,
        key: Key = client_ip,
        scope: str | None = None,
        on_missing_key: MissingKeyPolicy = "raise",
    ) -> MeterDependency:
        """Make a meter for FastAPI routes, for costs only known as the request goes on.

        A request is let in while its caller has anything left, and gets a
        429 if not. The endpoint then counts what the request cost with the
        [`Meter`][paceapi.ratelimit.meter.Meter] this resolves to, which has
        an example. Requests in flight together can take a caller past the
        limit. A token bucket has that debt paid back before the caller is
        let in again, and a window forgets it when the window has passed. A
        meter made while the limiter is switched off never counts.

        Args:
            *rates: The rates to count against, or one dependency that
                returns them.
            key: Who is counted, resolved as a FastAPI dependency. Defaults
                to [`client_ip`][paceapi.keys.client_ip].
            scope: A name for one bucket shared across routes. By default
                each route keeps its own.
            on_missing_key: `"raise"` fails a request whose key names
                nobody. `"skip"` hands it a meter that counts nothing.

        Returns:
            A dependency that resolves to the request's meter.

        Raises:
            TypeError: If no rate is given or an argument is of the wrong kind.
            ValueError: If the scope is empty or the policy is not a known one.
            InvalidRateError: If a rate given as text cannot be read.
            ImportError: If FastAPI is not installed.
        """
        from paceapi.integrations.fastapi import meter  # noqa: PLC0415 - only this needs FastAPI

        return meter(self, rates, key=key, scope=scope, on_missing_key=on_missing_key)

    def limited[**P](  # noqa: PLR0913 - the same independent options as a limit anywhere else
        self,
        *rates: RateLike,
        key: Key = client_ip,
        cost: int = 1,
        scope: str | None = None,
        on_missing_key: MissingKeyPolicy = "raise",
        count: CountPolicy = "all",
        failures: Collection[int] | None = None,
    ) -> Callable[[Callable[P, Response | Awaitable[Response]]], Callable[P, Awaitable[Response]]]:
        """Limit one Starlette endpoint.

        ```python
        @limiter.limited("10/second")
        async def search(request: Request) -> Response: ...
        ```

        It works on a function that takes the request, `async` or not, and on
        a method of an `HTTPEndpoint` class. A request over the limit raises
        [`RateLimitExceeded`][paceapi.ratelimit.exceeded.RateLimitExceeded],
        which Starlette sends as a 429 and which your app can handle its own
        way. The others carry the limiter's rate limit headers.

        In a FastAPI app, use [`limit`][paceapi.ratelimit.limiter.Limiter.limit]
        instead.

        Args:
            *rates: The rates to enforce, as [`Rate`][paceapi.rates.Rate]
                objects or text such as `"100/minute"`. At least one.
            key: Who each request is counted against. It is called with the
                request and nothing else.
            cost: How much each request counts for.
            scope: By default each endpoint keeps a bucket of its own, named
                after the function. Give a scope to share one bucket between
                endpoints, or to keep apart endpoints that share a name
                because one function made them all.
            on_missing_key: What to do when the key returns `None` or an
                empty string: `"raise"` fails the request with
                [`MissingKeyError`][paceapi.errors.MissingKeyError], and
                `"skip"` means the limit does not apply to it.
            count: `"failures"` counts a request only if it fails, whether
                the endpoint returns the error or raises it.
            failures: The statuses that are failures, such as `{401, 403}`.
                By default any status of 400 or above other than 429.

        Returns:
            A decorator. The endpoint it returns is always `async`; one that
            was not is still run on a worker thread.

        Raises:
            TypeError: If no rate is given, an argument is of the wrong kind,
                or the key needs more than the request.
            ValueError: If the cost is negative or could never fit the
                rates, the scope is empty, `on_missing_key` or `count` is not
                a known choice, or `failures` is given without
                `count="failures"` or holds something other than error
                statuses.
            InvalidRateError: If a rate given as text cannot be read.
        """
        from paceapi.integrations._limited import limited  # noqa: PLC0415 - it imports this module

        if not rates:
            msg = "limited() needs at least one rate, such as '100/minute'."
            raise TypeError(msg)
        return limited(
            self,
            rates,
            key=key,
            cost=cost,
            scope=scope,
            on_missing_key=on_missing_key,
            count=count,
            failures=failures,
        )

    @property
    def enabled(self) -> bool:
        """Whether the limiter is limiting at this moment.

        False while it is switched off, and inside a
        [`disabled`][paceapi.ratelimit.limiter.Limiter.disabled] block.
        It can be set at any time. Setting it inside such a block takes
        effect when the block is over: it does not end the block. Inside
        one it reads False whatever it was set to, so what is read there
        is not what to set it back to afterwards.

        Raises:
            TypeError: If it is set to anything but `True` or `False`.
        """
        return self._on and not self._blocks

    @enabled.setter
    def enabled(self, enabled: bool) -> None:
        self._on = yes_or_no(enabled)

    @contextmanager
    def disabled(self) -> Generator[None, None, None]:
        """Switch limiting off for the length of a `with` block.

        Meant for tests that are not about rate limits. It is off for the
        whole process, and not only for the task that opened the block.
        Blocks can be nested and can overlap, and the limiter limits
        again when the last of them is over, if it did before. To limit
        in one test among others that do not, leave that test out of the
        block: setting `enabled` inside one does not end it.
        """
        self._blocks += 1
        try:
            yield
        finally:
            self._blocks -= 1

    def _tell(self, send: Callable[[LimiterObserver], None]) -> None:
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
        caller = f"{{{part(scope)}:{part(key)}}}"
        return f"{self._prefix}:{caller}:{rate}:{self._algorithm.name}"
