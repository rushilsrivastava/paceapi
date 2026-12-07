"""One rate limit, ready to count a connection without FastAPI's help.

The Starlette middleware and decorator share this. Everything that can be
checked without a request is checked when the limit is made.
"""

from collections.abc import Awaitable, Callable, Sequence
from typing import cast, final

from starlette.datastructures import MutableHeaders
from starlette.requests import HTTPConnection

from paceapi.errors import MissingKeyError
from paceapi.integrations._checks import (
    check_cost,
    check_fits,
    check_key,
    check_missing_key_policy,
    failure_statuses,
    is_failure,
)
from paceapi.integrations._decisions import is_tightest_so_far, nobody, tightest_decision
from paceapi.keys import ClientIP, Key, not_read, resolve, takes_connection
from paceapi.ratelimit._peek import look
from paceapi.ratelimit.exceeded import RateLimitExceeded
from paceapi.ratelimit.limiter import Limiter
from paceapi.rates import Rate, RateLike, as_rate
from paceapi.stores.limiting import Decision


@final
class Counted:
    """A request a limit has looked at, and what the limit still has to do when it is over.

    Attributes:
        decision: Whether the request may go ahead.
    """

    def __init__(
        self, decision: Decision, settle: Callable[[int | None], Awaitable[None]] | None = None
    ) -> None:
        self.decision = decision
        self._settle = settle

    async def finished(self, status: int | None) -> None:
        """Tell the limit how the request ended. One that counts only failures counts now.

        Only the first telling counts, so a response that fails after it
        has started is not counted twice.

        Args:
            status: The status of the response, or `None` for an ending that
                is nobody's failure.
        """
        settle, self._settle = self._settle, None
        if settle is not None:
            await settle(status)


@final
class ConnectionLimit:
    """A limiter, some rates, and who and how much each request counts for.

    The arguments are typed loosely on purpose: this guards callers the type
    checker never saw.

    Raises:
        TypeError: If an argument is of the wrong kind, the key needs more
            than the connection, or only failures are counted and there are
            no rates.
        ValueError: If the cost is negative or could never fit the rates, or
            an option is not a known one.
        InvalidRateError: If a rate given as text cannot be read.
    """

    def __init__(  # noqa: PLR0913 - one private constructor carrying a limit's settings
        self,
        limiter: object,
        rates: Sequence[object],
        *,
        key: object,
        cost: object,
        on_missing_key: object,
        count: object = "all",
        failures: object = None,
    ) -> None:
        if not isinstance(limiter, Limiter):
            msg = f"limiter must be a Limiter; got {limiter!r}."
            raise TypeError(msg)
        self.limiter = limiter
        self.rates = _rates(rates)
        self._key = _connection_key(key)
        if callable(cost):
            msg = (
                "cost must be a whole number here. A cost that depends on the request is "
                "resolved by FastAPI, so use it with Limiter.limit() on a route."
            )
            raise TypeError(msg)
        check_cost(cost)
        self._cost = cast("int", cost)
        check_missing_key_policy(on_missing_key)
        self._skip_missing_key = on_missing_key == "skip"
        self._statuses = failure_statuses(count, failures)
        if self.rates:
            check_fits(self._cost, self.rates)
        elif self._statuses is not None:
            msg = "count='failures' needs rates to count them against, such as '5/minute'."
            raise TypeError(msg)

    async def count(self, connection: HTTPConnection, scope: str) -> Counted | None:
        """Count a request on its way in, or look at it if only failures are counted.

        Returns:
            What it came to, or `None` if the limit does not apply: there
            are no rates, the limiter is switched off, or the key named
            nobody and that was to be skipped.

        Raises:
            MissingKeyError: If the key named nobody and that is an error.
        """
        if not self.rates or not self.limiter.enabled:
            return None
        # Typed loosely, because a key may return anything whatever its type says.
        identity = cast("object", await resolve(self._key, connection))
        # A blank key names nobody, just as `None` does.
        if identity is None or (isinstance(identity, str) and not identity.strip()):
            if self._skip_missing_key:
                return None
            by_address = isinstance(self._key, ClientIP)
            raise MissingKeyError(nobody(scope, by_address=by_address))
        # A key that is not text is refused by the limiter, which says how to fix it.
        who = cast("str", identity)
        statuses = self._statuses
        if statuses is None:
            return Counted(await self.limiter.hit(who, *self.rates, cost=self._cost, scope=scope))
        seen = await look(self.limiter, who, self.rates, scope=scope)
        # A unit the look itself counted is one a failure need not count.
        owed = self._cost - seen.paid

        async def settle(status: int | None) -> None:
            if is_failure(status, statuses) and owed > 0:
                await self.limiter.hit(who, *self.rates, cost=owed, scope=scope, force=True)

        return Counted(seen.decision, settle)

    def denied(self, decision: Decision) -> RateLimitExceeded:
        """The 429 for a request that a decision turned away."""
        style = self.limiter.header_style
        headers = {} if style is None else dict(style.headers(decision))
        return RateLimitExceeded(decision, headers=headers)

    def record(self, connection: HTTPConnection, decision: Decision) -> None:
        """Note a decision on the request, so that whatever answers it can be described.

        A denial is noted too. Its headers are what a caller should see even
        if the app answers the 429 in its own way.
        """
        if self.limiter.header_style is not None:
            is_tightest_so_far(connection, decision)

    def describe(
        self, connection: HTTPConnection, headers: MutableHeaders, decision: Decision
    ) -> None:
        """Put on a response the headers of the tightest limit that counted its request.

        They replace any that are there, because a response object may be
        one the app sends again and again. Where no limit counted the
        request, as when a failed store let it through, those an earlier
        request left there are taken off.

        Args:
            connection: The request.
            headers: The response's headers.
            decision: What this limit decided for the request.
        """
        style = self.limiter.header_style
        if style is None:
            return
        tightest = tightest_decision(connection)
        if tightest is not None:
            headers.update(dict(style.headers(tightest)))
            return
        for name in style.headers(decision):
            del headers[name]


def _rates(rates: Sequence[object]) -> tuple[Rate, ...]:
    for rate in rates:
        if not isinstance(rate, (Rate, str)):
            msg = f"A rate must be a Rate or text such as '100/minute'; got {rate!r}."
            raise TypeError(msg)
    return tuple(dict.fromkeys(as_rate(rate) for rate in cast("Sequence[RateLike]", rates)))


def _connection_key(candidate: object) -> Key:
    """Refuse a key that could not be called with the connection alone."""
    check_key(candidate)
    if not callable(candidate):
        msg = f"key must be a callable that names the caller, such as client_ip; got {candidate!r}."
        raise TypeError(msg)
    key = cast("Key", candidate)
    if not takes_connection(key):
        name = getattr(key, "__name__", repr(key))
        msg = (
            f"The key {name} needs more than the connection, and here a key is called with "
            "the connection alone. A key that takes other parameters is resolved by "
            "FastAPI, so use it with Limiter.limit() on a route."
        )
        raise TypeError(msg + not_read(key))
    return key
