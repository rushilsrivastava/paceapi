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
from paceapi.integrations._checks import check_limit
from paceapi.integrations._routes import route_scope
from paceapi.keys import ClientIP, Key, client_ip
from paceapi.ratelimit.exceeded import RateLimitExceeded
from paceapi.ratelimit.limiter import (
    CostSource,
    Limiter,
    MissingKeyPolicy,
    RateLimitDependency,
    RateSource,
)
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
    name: str | None,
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
        name: A bucket shared by every route this limit is attached to, or
            `None` for a bucket per route.
        on_missing_key: What to do when the key returns `None`.

    Returns:
        A callable for `Depends(...)`. It resolves to the decision.

    Raises:
        TypeError: If no rate is given, an argument is of the wrong kind, a
            rate dependency is mixed with other rates, or a dependency takes
            a parameter that has no type.
        ValueError: If the cost is negative or could never fit the rates,
            the name is empty, or `on_missing_key` is not a known policy.
        InvalidRateError: If a rate given as text cannot be read.
    """
    check_limit(rates, key=key, cost=cost, name=name, on_missing_key=on_missing_key)
    sources = [rate for rate in rates if callable(rate)]
    fixed = tuple(as_rate(rate) for rate in rates if not callable(rate))
    if fixed and not callable(cost):
        tightest = min(fixed, key=lambda rate: rate.limit)
        if cost > tightest.limit:
            msg = (
                f"A cost of {cost} could never fit the rate {tightest}, so every request "
                "would be turned away."
            )
            raise ValueError(msg)
    return _RateLimit(
        limiter,
        sources[0] if sources else fixed,
        key=client_ip if key is None else key,
        cost=cost,
        name=name,
        skip_missing_key=on_missing_key == "skip",
    )


@final
class _RateLimit:
    """One rate limit, as something FastAPI can resolve.

    FastAPI reads `__signature__` to learn what to inject. Building it here,
    with the key wrapped in `Depends`, is what lets the key be any dependency
    of the app's own, resolved once per request and shared with the endpoint.
    """

    def __init__(  # noqa: PLR0913 - one private constructor carrying a policy's settings
        self,
        limiter: Limiter,
        rates: tuple[Rate, ...] | RateSource,
        *,
        key: Key,
        cost: int | CostSource,
        name: str | None,
        skip_missing_key: bool,
    ) -> None:
        self._limiter = limiter
        self._name = name
        self._skip_missing_key = skip_missing_key
        self._by_address = isinstance(key, ClientIP)
        parameters = [
            _injected("connection", HTTPConnection),
            _injected("response", Response),
            _injected("identity", Annotated[str | None, Depends(key)]),
        ]
        # A rate or cost that is a dependency becomes one more thing for
        # FastAPI to resolve; a fixed one is simply kept.
        self._rates: tuple[Rate, ...] = ()
        if callable(rates):
            parameters.append(_injected("rates", Annotated[object, Depends(rates)]))
        else:
            self._rates = rates
        self._cost = 1
        if callable(cost):
            parameters.append(_injected("cost", Annotated[int, Depends(cost)]))
        else:
            self._cost = cost
        self.__signature__ = inspect.Signature(parameters)

    async def __call__(self, **resolved: object) -> Decision:
        connection = cast("HTTPConnection", resolved["connection"])
        response = cast("Response | None", resolved["response"])
        identity = resolved["identity"]
        rates = _rates_from(resolved["rates"]) if "rates" in resolved else self._rates
        cost = cast("int", resolved.get("cost", self._cost))
        if not self._limiter.enabled:
            return _not_limited(rates[0])
        scope = route_scope(connection) if self._name is None else self._name

        # A blank key names nobody, just as `None` does. Counting it would put
        # every such caller in one bucket.
        if identity is None or (isinstance(identity, str) and not identity.strip()):
            if self._skip_missing_key:
                return _not_limited(rates[0])
            raise MissingKeyError(_nobody(scope, by_address=self._by_address))

        decision = await self._limiter.hit(cast("str", identity), *rates, cost=cost, scope=scope)
        style = self._limiter.headers
        headers = {} if style is None else dict(style.headers(decision))
        if not decision.allowed:
            raise RateLimitExceeded(decision, headers=headers)
        # A WebSocket has no response to put headers on.
        if response is not None and headers and _is_tightest_so_far(connection, decision):
            response.headers.update(headers)
        return decision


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


def _nobody(scope: str, *, by_address: bool) -> str:
    """Say why a request could not be counted, and what to do about it."""
    if by_address:
        return (
            f"The limit on {scope} counts callers by address, and the server gave no address "
            "for this connection, as happens over a Unix socket. Have your proxy pass the "
            "caller's address in a header it always sets, and key the limit on that, for "
            "example with header('X-Real-IP'). Or pass on_missing_key='skip' if such "
            "requests should not be limited."
        )
    return (
        f"The key for the limit on {scope} returned nothing, so there is no one to count "
        "this request against. Return a string, cover the gap with first_of(...), or pass "
        "on_missing_key='skip' if such requests should not be limited."
    )


def _is_tightest_so_far(connection: HTTPConnection, decision: Decision) -> bool:
    """Whether this decision leaves less than any other limit on the request has.

    Several limits can apply to one request. The headers describe the one
    the caller is closest to exhausting.
    """
    earlier = getattr(connection.state, "paceapi_decision", None)
    if isinstance(earlier, Decision) and earlier.remaining <= decision.remaining:
        return False
    connection.state.paceapi_decision = decision
    return True


def _not_limited(rate: Rate) -> Decision:
    return Decision(allowed=True, rate=rate, remaining=rate.limit, reset_after=0.0, retry_after=0.0)
