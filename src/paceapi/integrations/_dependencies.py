"""The FastAPI dependencies behind `Limiter.limit()` and `Limiter.meter()`.

This module needs FastAPI. It is imported when one of the two is first
called, so the rest of paceapi works without FastAPI installed.
"""

import inspect
from collections.abc import AsyncGenerator, Sequence
from typing import Annotated, Final, cast, final

from starlette.requests import HTTPConnection
from starlette.responses import Response

from paceapi.errors import MissingKeyError
from paceapi.integrations._checks import failed_with, is_failure
from paceapi.integrations._decisions import is_tightest_so_far, nobody, not_limited, turned_away
from paceapi.integrations._routes import route_scope
from paceapi.keys import ClientIP, Key
from paceapi.ratelimit._options import whole_cost
from paceapi.ratelimit._peek import look
from paceapi.ratelimit.limiter import CostSource, Limiter, RateSource
from paceapi.ratelimit.meter import Meter
from paceapi.rates import Rate, RateLike, as_rate
from paceapi.stores.limiting import Decision

try:
    from fastapi import Depends
    from fastapi.exceptions import RequestValidationError
except ModuleNotFoundError as _error:
    if _error.name != "fastapi":  # FastAPI is installed, and something it needs is not
        raise
    _needs_fastapi = (
        "Limiter.limit() and Limiter.meter() build FastAPI dependencies, and that needs "
        "FastAPI installed."
    )
    raise ImportError(_needs_fastapi) from None

# After the above, since it needs FastAPI as well: one without it is told so once, there.
from paceapi.integrations._request_keys import asked

_UNREADABLE: Final = 422
"""The status FastAPI answers a request with when it cannot read its parameters or body."""


class Resolved:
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
            *asked("identity", key),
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

    def _answer(
        self,
        resolved: dict[str, object],
        decision: Decision,
        *,
        cost: int = 0,
        rates: Sequence[Rate] = (),
    ) -> None:
        """Turn a caller who is over the limit away, or put the headers on the response.

        Args:
            resolved: What FastAPI resolved for the request.
            decision: What the limiter decided.
            cost: What the request cost, where it was counted on its way in.
            rates: The rates it was counted against.
        """
        connection = cast("HTTPConnection", resolved["connection"])
        response = cast("Response | None", resolved["response"])
        style = self._limiter.header_style
        headers = {} if style is None else dict(style.headers(decision))
        if not decision.allowed:
            # Noted for the middleware, in case the app answers the 429 in a
            # way of its own that leaves the headers off.
            if headers:
                is_tightest_so_far(connection, decision)
            raise turned_away(decision, headers, cost=cost, rates=rates)
        # A WebSocket has no response to put headers on.
        if response is not None and headers and is_tightest_so_far(connection, decision):
            response.headers.update(headers)


class Counted(Resolved):
    """A limit with a cost for each request, fixed or resolved by FastAPI."""

    def __init__(  # noqa: PLR0913 - one private constructor carrying a policy's settings
        self,
        limiter: Limiter,
        rates: tuple[Rate, ...] | RateSource,
        *,
        key: Key,
        cost: int | CostSource,
        scope: str | None,
        skip_missing_key: bool,
        statuses: frozenset[int],
    ) -> None:
        super().__init__(limiter, rates, key=key, scope=scope, skip_missing_key=skip_missing_key)
        # The statuses that are failures, for a limit that counts only
        # those. Empty stands for any status of 400 or above.
        self._statuses = statuses
        self._cost = 1
        if callable(cost):
            self._parameters.append(_injected("cost", Annotated[int, Depends(cost)]))
        else:
            self._cost = cost

    def _cost_of(self, resolved: dict[str, object]) -> int:
        return cast("int", resolved.get("cost", self._cost))


@final
class RateLimit(Counted):
    """One rate limit: each request is counted on its way in."""

    async def __call__(self, **resolved: object) -> Decision:
        caller, rates, scope = self._who(resolved)
        if caller is None:
            return not_limited(rates[0])
        cost = self._cost_of(resolved)
        decision = await self._limiter.hit(caller, *rates, cost=cost, scope=scope)
        self._answer(resolved, decision, cost=cost, rates=rates)
        return decision


@final
class OnlyFailures(Counted):
    """A rate limit that counts a request only if it fails.

    FastAPI runs a dependency that yields up to its `yield` before the
    endpoint, and hands it any exception that passes through it. It is told
    about exceptions and never sees a response, so a failure that is raised
    counts, and one that is returned as a response does not.
    """

    async def __call__(self, **resolved: object) -> AsyncGenerator[Decision]:
        caller, rates, scope = self._who(resolved)
        if caller is None:
            yield not_limited(rates[0])
            return
        # Checked now, so that a cost that is a mistake does not wait for a failure to show.
        cost = whole_cost(self._cost_of(resolved))
        seen = await look(self._limiter, caller, rates, scope=scope)
        self._answer(resolved, seen.decision)
        try:
            yield seen.decision
        except Exception as error:
            unreadable = isinstance(error, RequestValidationError)
            status = _UNREADABLE if unreadable else failed_with(error)
            # A unit the look itself counted is one this failure need not count.
            owed = cost - seen.paid
            if is_failure(status, self._statuses) and owed > 0:
                await self._limiter.hit(caller, *rates, cost=owed, scope=scope, force=True)
            raise


@final
class Metered(Resolved):
    """A meter: a caller with anything left is let in, and the endpoint counts the rest."""

    async def __call__(self, **resolved: object) -> Meter:
        caller, rates, scope = self._who(resolved)
        if caller is None:
            return Meter(self._limiter, None, rates, scope=scope)
        seen = await look(self._limiter, caller, rates, scope=scope)
        self._answer(resolved, seen.decision)
        return Meter(self._limiter, caller, rates, scope=scope)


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


def key_parameters(index: int, key: Key) -> list[inspect.Parameter]:
    """One of several keys, as parameters for FastAPI to resolve and pass by name."""
    return asked(f"key{index}", key)
