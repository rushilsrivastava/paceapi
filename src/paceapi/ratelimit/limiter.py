"""The limiter: checks a key against one or more rates and returns one decision."""

from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Generator, Sequence
from contextlib import contextmanager
from typing import Final, final

from starlette.responses import Response

from paceapi._clocks import a_clock
from paceapi.clock import Clock
from paceapi.keys import Key, client_ip
from paceapi.observe import DecisionEvent, LimiterObserver
from paceapi.policies import CountPolicy, MissingKeyPolicy, StoreErrorPolicy
from paceapi.ratelimit._behind import Behind
from paceapi.ratelimit._buckets import combine, part
from paceapi.ratelimit._guard import Guard, open_decision
from paceapi.ratelimit._options import (
    a_store,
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
"""The return type of `Limiter.limit()`: a callable to wrap in FastAPI's `Depends`."""

type RateSource = (
    Callable[..., RateLike | Sequence[RateLike]]
    | Callable[..., Awaitable[RateLike | Sequence[RateLike]]]
)
"""A dependency that returns the rate, or rates, for the current request."""

type CostSource = Callable[..., int] | Callable[..., Awaitable[int]]
"""A dependency that returns the cost of the current request."""

type MeterDependency = Callable[..., Awaitable[Meter]]
"""The return type of `Limiter.meter()`: a callable to wrap in FastAPI's `Depends`."""

_X_RATE_LIMIT: Final = XRateLimitHeaders()
"""The header style a limiter uses unless it is given another."""


@final
class Limiter:
    """Decide whether an action is allowed, based on how often it has occurred.

    A limiter counts costs against rates. Each combination of scope, key and
    rate has its own bucket:

    ```python
    limiter = Limiter()
    decision = await limiter.hit("user:42", "100/minute")
    if not decision.allowed:
        ...  # reject the request for decision.retry_after seconds
    ```

    Args:
        store: The store that holds the counts. Defaults to a new
            [`MemoryStore`][paceapi.stores.memory.MemoryStore].
        algorithm: The algorithm that turns counts into decisions. Defaults
            to [`SlidingWindow`][paceapi.ratelimit.algorithms.SlidingWindow].
        clock: The time source. By default the store uses its own clock.
            It can be set later, as
            [`clock`][paceapi.ratelimit.limiter.Limiter.clock].
        prefix: The prefix of every storage key, which separates this
            limiter's keys from anything else in the same store.
        enabled: Whether limits are enforced. When false, every call is
            allowed and the store is never called.
        on_store_error: The policy when no store can count a request:
            `"allow"` the request, `"deny"` it, or `"raise"` the store's
            error. The failure is logged on the `paceapi` logger, as a
            warning under `"allow"` and as an error under `"deny"`, at
            most once per minute while it lasts, and once more when the
            store has recovered.
            Under `"raise"`, a failure that propagates is not logged.
            If the fallback store counts the request, the primary
            failure is still logged as a warning.
        store_timeout: The maximum time one store call may take, in
            seconds. A call that exceeds it is abandoned and counts as a
            failure. Time spent queued for the store, or while the event
            loop is stalled, is excluded. Time spent opening a connection
            is included. `None` waits for the store indefinitely.
        store_cooldown: The maximum time, in seconds, between two attempts
            on a store that keeps failing. After three consecutive
            failures, one request at a time probes whether the store has
            recovered, and the other requests bypass it without waiting.
            `None` calls the store on every request.
        fallback: A second store to count in while the first is failing,
            such as a `MemoryStore()` behind a Redis store. Limits are then
            enforced per process until the first store recovers. If the
            fallback also fails, `on_store_error` applies.
        observers: Observers notified of every decision and every store
            failure. Their methods are called synchronously. An observer
            that raises is logged, at most once per minute, and otherwise
            ignored.
        header_style: The format web integrations use to report a decision
            in response headers. `None` sends no headers except
            `Retry-After` on a denial.

    Raises:
        TypeError: If `store`, `fallback`, `algorithm` or `clock` is a class
            instead of an instance, or is not a store, an algorithm or a
            clock at all, `header_style` is neither a header style nor
            `None`, an observer's methods are async, a timeout is not a
            number, or `enabled` is not `True` or `False`.
        ValueError: If `on_store_error` is not one of the three policies,
            or a timeout is not greater than zero and finite.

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
        a_clock(clock)
        self._on = yes_or_no(enabled)
        self._blocks = 0
        self.header_style: Final[HeaderStyle | None] = header_style
        self._report = Reporter()
        self._algorithm: Algorithm = SlidingWindow() if algorithm is None else algorithm
        self._clock = clock
        self._prefix = part(prefix)
        self._observers = tuple(observers)
        self._store: LimiterStore = MemoryStore() if store is None else store
        self._fallback = fallback
        self._waits = self._may_wait()
        self._behind = Behind(self._report.unheard)
        self._guard = Guard(
            self._store,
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
        """Count a cost against one or more rates and return the decision.

        The cost must fit every rate. If it does not fit one of them, it is
        counted against none.

        Args:
            key: The caller being limited, such as a user ID or an IP address.
            *rates: The rates to enforce, as [`Rate`][paceapi.rates.Rate]
                objects or strings such as `"100/minute"`. At least one.
            cost: The cost to count. Zero checks the limit without counting.
            scope: The resource being limited, such as a route. Each scope
                has its own counts for the same key. `None` means no scope.
            force: Count the cost even if it does not fit. Use it for costs
                known only after the work is done. A forced cost is counted
                even if the task awaiting the decision is cancelled in the
                meantime, as happens when a client disconnects from a
                streamed response and the task about to charge for it is
                cancelled. From that point `store_timeout` bounds the call,
                not a deadline on the request. If the store then fails with
                no caller left to raise the error to, the failure is logged.

        Returns:
            The decision. With several rates, it is the denial with the
            longest wait, or otherwise the decision with the least
            remaining.

        Raises:
            TypeError: If no rate is given, the key is not a string, the
                scope is neither a string nor `None`, or the cost is not an
                integer.
            ValueError: If the cost is negative, or the scope is empty.
            InvalidRateError: If a rate string cannot be parsed.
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
        """Build a rate limit dependency to attach to FastAPI routes with `Depends`.

        ```python
        @app.get("/search", dependencies=[Depends(limiter.limit("10/second"))])
        async def search(q: str) -> list[str]: ...
        ```

        The same limit can be attached to a router or to the whole app
        through their `dependencies`. A request over the limit is rejected
        with a 429 and `Retry-After`. Allowed requests carry headers that
        report how much remains.

        Args:
            *rates: The rates to enforce, as [`Rate`][paceapi.rates.Rate]
                objects or strings such as `"100/minute"`. At least one.
                Alternatively, a single dependency that returns the rate, or
                rates, for each request, which gives different plans
                different limits.
            key: The key each request is counted against. It is resolved as
                a FastAPI dependency, so it can depend on your own
                dependencies, such as the current user. Write it with
                `async def` unless it blocks. Defaults to
                [`client_ip`][paceapi.keys.client_ip].
            cost: The cost of each request, or a dependency that returns it.
            scope: By default each route has its own bucket. Pass a scope to
                share one bucket across every route the limit is attached
                to.
            on_missing_key: The policy when the key returns `None` or an
                empty string. `"raise"` fails the request with
                [`MissingKeyError`][paceapi.errors.MissingKeyError], so a
                missing key cannot disable a limit unnoticed. `"skip"`
                exempts the request from the limit.
            count: `"failures"` counts a request only if it ends in an
                error, as a login throttle requires. A caller with no
                failures remaining is rejected before the endpoint runs.
            failures: The status codes that count as failures, such as
                `{401, 403}`. By default, any status of 400 or above except
                429.

        Returns:
            A dependency that resolves to the
            [`Decision`][paceapi.stores.limiting.Decision].

        Raises:
            TypeError: If no rate is given, an argument has the wrong type,
                a rate dependency is mixed with other rates, or a
                dependency has a parameter without a type annotation.
            ValueError: If the cost is negative or could never fit the
                rates, the scope is empty, or an option is not a recognized
                value.
            InvalidRateError: If a rate string cannot be parsed.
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
        """Build a meter for FastAPI routes, for costs known only as the request runs.

        A request is allowed while its caller has any quota remaining, and
        rejected with a 429 otherwise. The endpoint then counts the
        request's cost with the [`Meter`][paceapi.ratelimit.meter.Meter]
        this resolves to. See that class for an example.

        - **Concurrent requests:** Requests in flight at the same time can
          take a caller past the limit. A token bucket has that debt repaid
          before the caller is allowed again. A fixed window drops it at
          the window's boundary, and a sliding window carries a weighted
          share of it into the next window.
        - **Disabled limiter:** A meter built while the limiter is disabled
          never counts.

        Args:
            *rates: The rates to count against, or one dependency that
                returns them.
            key: The key each request is counted against, resolved as a
                FastAPI dependency. Defaults to
                [`client_ip`][paceapi.keys.client_ip].
            scope: A name for one bucket shared across routes. By default
                each route has its own bucket.
            on_missing_key: `"raise"` fails a request with a missing key.
                `"skip"` gives it a meter that counts nothing.

        Returns:
            A dependency that resolves to the request's meter.

        Raises:
            TypeError: If no rate is given or an argument has the wrong type.
            ValueError: If the scope is empty or the policy is not a
                recognized value.
            InvalidRateError: If a rate string cannot be parsed.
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
        """Rate limit a single Starlette endpoint.

        ```python
        @limiter.limited("10/second")
        async def search(request: Request) -> Response: ...
        ```

        It decorates a function that takes the request, sync or `async`, or
        a method of an `HTTPEndpoint` class. A request over the limit raises
        [`RateLimitExceeded`][paceapi.ratelimit.exceeded.RateLimitExceeded],
        which Starlette sends as a 429 and which your app can handle in its
        own exception handler. Allowed requests carry the limiter's rate
        limit headers.

        In a FastAPI app, use [`limit`][paceapi.ratelimit.limiter.Limiter.limit]
        instead.

        Args:
            *rates: The rates to enforce, as [`Rate`][paceapi.rates.Rate]
                objects or strings such as `"100/minute"`. At least one.
            key: The key each request is counted against. It is called with
                the request as its only argument.
            cost: The cost of each request.
            scope: By default each endpoint has its own bucket, named after
                the function. Pass a scope to share one bucket between
                endpoints, or to separate endpoints that share a name
                because the same function generated them all.
            on_missing_key: The policy when the key returns `None` or an
                empty string: `"raise"` fails the request with
                [`MissingKeyError`][paceapi.errors.MissingKeyError], and
                `"skip"` exempts the request from the limit.
            count: `"failures"` counts a request only if it fails, whether
                the endpoint returns the error response or raises it.
            failures: The status codes that count as failures, such as
                `{401, 403}`. By default, any status of 400 or above except
                429.

        Returns:
            A decorator. The decorated endpoint is always `async`. A sync
            endpoint still runs in a worker thread.

        Raises:
            TypeError: If no rate is given, an argument has the wrong type,
                or the key needs more than the request.
            ValueError: If the cost is negative or could never fit the
                rates, the scope is empty, `on_missing_key` or `count` is not
                a recognized value, or `failures` is given without
                `count="failures"` or contains anything other than error
                status codes.
            InvalidRateError: If a rate string cannot be parsed.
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
    def store(self) -> LimiterStore:
        """The store that holds the counts.

        It can be set after the limiter is created. Routes are decorated
        with the limiter when their module is imported; set the store
        when the app starts, if its client can only be created then, and
        in tests, to start each test with nothing counted.

        Counts in the previous store stay there and are no longer read,
        and its failures are forgotten: the new store is called on the
        next request. The `fallback` store is unchanged.

        Raises:
            TypeError: If it is set to a class instead of an instance, or
                to something that is not a store. The limiter then keeps
                the store it had.
        """
        return self._store

    @store.setter
    def store(self, store: LimiterStore) -> None:
        a_store(store)
        self._guard.count_in(store)  # first: a store it cannot take changes nothing
        self._store = store
        self._waits = self._may_wait()

    @property
    def clock(self) -> Clock | None:
        """The time source, or `None` when the store uses its own clock.

        It can be set after the limiter is created, as a test does to
        control time in a limiter that was created when its module was
        imported.

        Counts in the store were made by the previous clock, so set a new
        [`store`][paceapi.ratelimit.limiter.Limiter.store] with it. The
        failures of the store and of the `fallback` are forgotten: each
        is called on the next request. The `fallback` cannot be set
        later, so what it counted by the previous clock stays in it.

        Raises:
            TypeError: If it is set to a class instead of an instance, or
                to something that has no `now`. The limiter then keeps
                the clock it had.
        """
        return self._clock

    @clock.setter
    def clock(self, clock: Clock | None) -> None:
        a_clock(clock)
        self._guard.keep_time_by(clock)
        self._clock = clock

    def _may_wait(self) -> bool:
        # A store in memory answers without waiting, so nothing can come between a
        # count and its answer, and there is nothing to carry through.
        stores = (self._store, self._fallback)
        return not all(isinstance(each, MemoryStore) for each in stores if each is not None)

    @property
    def enabled(self) -> bool:
        """Whether the limiter is currently enforcing limits.

        False while the limiter is disabled, and inside a
        [`disabled`][paceapi.ratelimit.limiter.Limiter.disabled] block.
        It can be set at any time. Setting it inside a `disabled` block
        takes effect when the block exits and does not end the block.
        Inside a block it reads False regardless of the value it was set
        to, so a value read there is not the value to restore afterwards.

        Raises:
            TypeError: If it is set to anything but `True` or `False`.
        """
        return self._on and not self._blocks

    @enabled.setter
    def enabled(self, enabled: bool) -> None:
        self._on = yes_or_no(enabled)

    @contextmanager
    def disabled(self) -> Generator[None, None, None]:
        """Disable limiting for the duration of a `with` block.

        Intended for tests that do not exercise rate limits.

        - **Every task:** This limiter is disabled for every task in the
          process, not only for the task that entered the block.
        - **Nesting:** Blocks can be nested and can overlap. Limiting
          resumes when the last block exits, if it was enabled before.
        - **Limiting one test:** To enforce limits in one test among others
          that do not, keep that test outside the block. Setting `enabled`
          inside a block does not end it.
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
