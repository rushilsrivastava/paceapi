"""FastAPI integration: rate limits as dependencies.

This module needs FastAPI. It is imported when `Limiter.limit()` is first
called, so the rest of paceapi works without FastAPI installed.
"""

import inspect
from collections.abc import Sequence
from typing import Annotated, cast, final

from starlette.requests import HTTPConnection
from starlette.responses import Response

from paceapi.errors import MissingKeyError
from paceapi.integrations._checks import check_fits, check_limit
from paceapi.integrations._decisions import is_tightest_so_far, nobody, not_limited
from paceapi.integrations._routes import route_scope
from paceapi.keys import ClientIP, Key, client_ip
from paceapi.ratelimit._peek import look
from paceapi.ratelimit.exceeded import RateLimitExceeded
from paceapi.ratelimit.limiter import (
    CostSource,
    Limiter,
    MeterDependency,
    MissingKeyPolicy,
    RateLimitDependency,
    RateSource,
)
from paceapi.ratelimit.meter import Meter
from paceapi.rates import Rate, RateLike, as_rate
from paceapi.stores.limiting import Decision

try:
    from fastapi import Depends
except ModuleNotFoundError as _error:
    if _error.name != "fastapi":  # FastAPI is installed, and something it needs is not
        raise
    _needs_fastapi = "Limiter.limit() builds a FastAPI dependency, so it needs FastAPI installed."
    raise ImportError(_needs_fastapi) from None


def rate_limit(  # noqa: PLR0913 - mirrors Limiter.limit, whose options are independent
    limiter: Limiter,
    rates: Sequence[RateLike | RateSource],
    *,
    key: Key | None,
    cost: int | CostSource,
    scope: str | None,
    on_missing_key: MissingKeyPolicy,
) -> RateLimitDependency:
    """Build the dependency behind `Limiter.limit()`.

    Everything that can be checked without a request is checked here, so a
    mistake in a limit fails when the app is defined.

    Args:
        limiter: The limiter that counts.
        rates: The rates to enforce, or one dependency that returns them.
        key: Who each request is counted against. `None` means the caller's address.
        cost: How much each request counts for, or a dependency that returns it.
        scope: A name for one bucket shared by every route this limit is
            attached to, or `None` for a bucket per route.
        on_missing_key: What to do when the key returns `None`.

    Returns:
        A callable for `Depends(...)`. It resolves to the decision.

    Raises:
        TypeError: If no rate is given, an argument is of the wrong kind, a
            rate dependency is mixed with other rates, or a dependency takes
            a parameter that has no type.
        ValueError: If the cost is negative or could never fit the rates,
            the scope is empty, or `on_missing_key` is not a known policy.
        InvalidRateError: If a rate given as text cannot be read.
    """
    check_limit(rates, key=key, cost=cost, scope=scope, on_missing_key=on_missing_key)
    sources = [rate for rate in rates if callable(rate)]
    fixed = tuple(as_rate(rate) for rate in rates if not callable(rate))
    if fixed and not callable(cost):
        check_fits(cost, fixed)
    return _RateLimit(
        limiter,
        sources[0] if sources else fixed,
        key=client_ip if key is None else key,
        cost=cost,
        scope=scope,
        skip_missing_key=on_missing_key == "skip",
    )


def meter(
    limiter: Limiter,
    rates: Sequence[RateLike | RateSource],
    *,
    key: Key | None,
    scope: str | None,
    on_missing_key: MissingKeyPolicy,
) -> MeterDependency:
    """Build the dependency behind `Limiter.meter()`.

    Args:
        limiter: The limiter that counts.
        rates: The rates to count against, or one dependency that returns them.
        key: Who is counted. `None` means the caller's address.
        scope: A name for one bucket shared across routes, or `None` for a
            bucket per route.
        on_missing_key: What to do when the key returns `None`.

    Returns:
        A callable for `Depends(...)`. It resolves to the request's meter.

    Raises:
        TypeError: If no rate is given or an argument is of the wrong kind.
        ValueError: If the scope is empty or `on_missing_key` is not a known policy.
        InvalidRateError: If a rate given as text cannot be read.
    """
    check_limit(rates, key=key, cost=1, scope=scope, on_missing_key=on_missing_key)
    sources = [rate for rate in rates if callable(rate)]
    fixed = tuple(as_rate(rate) for rate in rates if not callable(rate))
    return _Metered(
        limiter,
        sources[0] if sources else fixed,
        key=client_ip if key is None else key,
        scope=scope,
        skip_missing_key=on_missing_key == "skip",
    )


class _Resolved:
    """What a limit needs from a request, as something FastAPI can resolve.

    FastAPI reads `__signature__` to learn what to inject. Building it here,
    with the key wrapped in `Depends`, is what lets the key be any dependency
    of the app's own, resolved once per request and shared with the endpoint.
    """

    def __init__(
        self,
        limiter: Limiter,
        rates: tuple[Rate, ...] | RateSource,
        *,
        key: Key,
        scope: str | None,
        skip_missing_key: bool,
    ) -> None:
        self._limiter = limiter
        self._scope = scope
        self._skip_missing_key = skip_missing_key
        self._by_address = isinstance(key, ClientIP)
        self._parameters = [
            _injected("connection", HTTPConnection),
            _injected("response", Response),
            _injected("identity", Annotated[str | None, Depends(key)]),
        ]
        # A rate that is a dependency becomes one more thing for FastAPI to
        # resolve; fixed ones are simply kept.
        self._rates: tuple[Rate, ...] = ()
        if callable(rates):
            self._parameters.append(_injected("rates", Annotated[object, Depends(rates)]))
        else:
            self._rates = rates

    @property
    def __signature__(self) -> inspect.Signature:
        return inspect.Signature(self._parameters)

    def _who(self, resolved: dict[str, object]) -> tuple[str | None, tuple[Rate, ...], str]:
        """Who is calling, which rates apply, and in which scope.

        Returns:
            The caller is `None` if the limit does not apply to this request:
            the limiter is switched off, or nobody was named and that is to
            be skipped.

        Raises:
            MissingKeyError: If nobody was named and that is an error.
        """
        connection = cast("HTTPConnection", resolved["connection"])
        identity = resolved["identity"]
        rates = _rates_from(resolved["rates"]) if "rates" in resolved else self._rates
        scope = route_scope(connection) if self._scope is None else self._scope
        if not self._limiter.enabled:
            return None, rates, scope
        # A blank key names nobody, just as `None` does. Counting it would put
        # every such caller in one bucket.
        if identity is None or (isinstance(identity, str) and not identity.strip()):
            if self._skip_missing_key:
                return None, rates, scope
            raise MissingKeyError(nobody(scope, by_address=self._by_address))
        return cast("str", identity), rates, scope

    def _answer(self, resolved: dict[str, object], decision: Decision) -> None:
        """Turn a caller who is over the limit away, or put the headers on the response."""
        connection = cast("HTTPConnection", resolved["connection"])
        response = cast("Response | None", resolved["response"])
        style = self._limiter.headers
        headers = {} if style is None else dict(style.headers(decision))
        if not decision.allowed:
            # Noted for the middleware, in case the app answers the 429 in a
            # way of its own that leaves the headers off.
            if headers:
                is_tightest_so_far(connection, decision)
            raise RateLimitExceeded(decision, headers=headers)
        # A WebSocket has no response to put headers on.
        if response is not None and headers and is_tightest_so_far(connection, decision):
            response.headers.update(headers)


@final
class _RateLimit(_Resolved):
    """One rate limit: each request is counted on its way in."""

    def __init__(  # noqa: PLR0913 - one private constructor carrying a policy's settings
        self,
        limiter: Limiter,
        rates: tuple[Rate, ...] | RateSource,
        *,
        key: Key,
        cost: int | CostSource,
        scope: str | None,
        skip_missing_key: bool,
    ) -> None:
        super().__init__(limiter, rates, key=key, scope=scope, skip_missing_key=skip_missing_key)
        self._cost = 1
        if callable(cost):
            self._parameters.append(_injected("cost", Annotated[int, Depends(cost)]))
        else:
            self._cost = cost

    async def __call__(self, **resolved: object) -> Decision:
        caller, rates, scope = self._who(resolved)
        if caller is None:
            return not_limited(rates[0])
        cost = cast("int", resolved.get("cost", self._cost))
        decision = await self._limiter.hit(caller, *rates, cost=cost, scope=scope)
        self._answer(resolved, decision)
        return decision


@final
class _Metered(_Resolved):
    """A meter: a caller with anything left is let in, and the endpoint counts the rest."""

    async def __call__(self, **resolved: object) -> Meter:
        caller, rates, scope = self._who(resolved)
        if caller is None:
            return Meter(self._limiter, None, rates, scope=scope)
        seen = await look(self._limiter, caller, rates, scope=scope)
        self._answer(resolved, seen.decision)
        return Meter(self._limiter, caller, rates, scope=scope, paid=seen.paid)


def keys_signature(keys: Sequence[Key]) -> inspect.Signature:
    """Describe several keys to FastAPI as dependencies to resolve.

    Used by [`first_of`][paceapi.keys.first_of] and
    [`combine`][paceapi.keys.combine].

    Args:
        keys: The keys, in order.

    Returns:
        A signature with one keyword-only parameter per key, named `key0`,
        `key1` and so on.
    """
    return inspect.Signature(
        [
            _injected(f"key{index}", Annotated[str | None, Depends(key)])
            for index, key in enumerate(keys)
        ]
    )


def _rates_from(value: object) -> tuple[Rate, ...]:
    """Read what a rate dependency returned."""
    if isinstance(value, (Rate, str)):
        return (as_rate(value),)
    if isinstance(value, Sequence) and value:
        return tuple(as_rate(rate) for rate in cast("Sequence[RateLike]", value))
    msg = f"A rate source must return a rate or a sequence of rates, not {value!r}."
    raise TypeError(msg)


def _injected(name: str, annotation: object) -> inspect.Parameter:
    return inspect.Parameter(name, inspect.Parameter.KEYWORD_ONLY, annotation=annotation)
