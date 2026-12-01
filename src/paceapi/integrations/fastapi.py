"""FastAPI integration: rate limits as dependencies.

This module needs FastAPI. It is imported when `Limiter.limit()` is first
called, so the rest of paceapi works without FastAPI installed.
"""

import inspect
from collections.abc import Sequence
from typing import Annotated, Final, cast, final

from starlette.requests import HTTPConnection
from starlette.responses import Response

from paceapi.errors import MissingKeyError
from paceapi.keys import Key, client_ip
from paceapi.ratelimit.exceeded import RateLimitExceeded
from paceapi.ratelimit.limiter import Limiter, MissingKeyPolicy, RateLimitDependency
from paceapi.rates import Rate, RateLike, as_rate
from paceapi.stores.limiting import Decision

try:
    from fastapi import Depends
except ImportError:
    _needs_fastapi = "Limiter.limit() builds a FastAPI dependency, so it needs FastAPI installed."
    raise ImportError(_needs_fastapi) from None

_MISSING_KEY_POLICIES: Final[frozenset[str]] = frozenset({"error", "skip"})


def rate_limit(  # noqa: PLR0913 - mirrors Limiter.limit, whose options are independent
    limiter: Limiter,
    rates: Sequence[RateLike],
    *,
    key: Key | None,
    cost: int,
    name: str | None,
    on_missing_key: MissingKeyPolicy,
) -> RateLimitDependency:
    """Build the dependency behind `Limiter.limit()`.

    Everything that can be checked without a request is checked here, so a
    mistake in a limit fails when the app is defined.

    Args:
        limiter: The limiter that counts.
        rates: The rates to enforce.
        key: Who each request is counted against. `None` means the caller's address.
        cost: How much each request counts for.
        name: A bucket shared by every route this limit is attached to, or
            `None` for a bucket per route.
        on_missing_key: What to do when the key returns `None`.

    Returns:
        A callable for `Depends(...)`. It resolves to the decision.

    Raises:
        TypeError: If no rate is given.
        ValueError: If the cost is negative, the name is empty, or
            `on_missing_key` is not a known policy.
        InvalidRateError: If a rate given as text cannot be read.
    """
    if not rates:
        msg = "limit() needs at least one rate, such as '100/minute'."
        raise TypeError(msg)
    if cost < 0:
        msg = f"cost must not be negative; got {cost!r}."
        raise ValueError(msg)
    if name is not None and not name.strip():
        msg = "name must not be empty; leave it out to keep a bucket per route."
        raise ValueError(msg)
    if on_missing_key not in _MISSING_KEY_POLICIES:
        msg = f"on_missing_key must be 'error' or 'skip', not {on_missing_key!r}."
        raise ValueError(msg)
    return _RateLimit(
        limiter,
        tuple(as_rate(rate) for rate in rates),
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
        rates: tuple[Rate, ...],
        *,
        key: Key,
        cost: int,
        name: str | None,
        skip_missing_key: bool,
    ) -> None:
        self._limiter = limiter
        self._rates = rates
        self._cost = cost
        self._name = name
        self._skip_missing_key = skip_missing_key
        self.__signature__ = inspect.Signature(
            [
                _injected("connection", HTTPConnection),
                _injected("response", Response),
                _injected("identity", Annotated[str | None, Depends(key)]),
            ]
        )

    async def __call__(self, **resolved: object) -> Decision:
        connection = cast("HTTPConnection", resolved["connection"])
        response = cast("Response | None", resolved["response"])
        identity = cast("str | None", resolved["identity"])
        scope = _scope(connection) if self._name is None else self._name

        if identity is None:
            if self._skip_missing_key:
                return _not_limited(self._rates[0])
            msg = (
                f"The key for the limit on {scope} returned nothing, so there is no one to "
                "count this request against. Return a string, cover the gap with "
                "first_of(...), or pass on_missing_key='skip' if such requests should "
                "not be limited."
            )
            raise MissingKeyError(msg)

        decision = await self._limiter.hit(identity, *self._rates, cost=self._cost, scope=scope)
        style = self._limiter.headers
        headers = {} if style is None else dict(style.headers(decision))
        if not decision.allowed:
            raise RateLimitExceeded(decision, headers=headers)
        # A WebSocket has no response to put headers on.
        if response is not None and headers and _is_tightest_so_far(connection, decision):
            response.headers.update(headers)
        return decision


def _injected(name: str, annotation: object) -> inspect.Parameter:
    return inspect.Parameter(name, inspect.Parameter.KEYWORD_ONLY, annotation=annotation)


def _scope(connection: HTTPConnection) -> str:
    """Name the route a request matched, so each route keeps its own bucket.

    The route's path template is used, not the path requested, so
    `/items/1` and `/items/2` count against the same bucket.
    """
    route = connection.scope.get("route")
    template = getattr(route, "path", None)
    path = connection.scope.get("path", "") if template is None else template
    method = connection.scope.get("method", "WEBSOCKET")
    return f"{method} {connection.scope.get('root_path', '')}{path}"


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
