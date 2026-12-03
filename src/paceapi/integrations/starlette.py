"""Starlette integration: a limit on the whole app as middleware, or on one endpoint.

This module depends only on Starlette, so it works in an app without
FastAPI. The middleware works in FastAPI apps as well.
"""

from collections.abc import Collection, Sequence
from typing import cast, final

from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from paceapi.integrations._cache_middleware import ResponseCacheMiddleware
from paceapi.integrations._checks import check_scope, failed_with
from paceapi.integrations._coalescing import CoalescingMiddleware
from paceapi.integrations._deadline import DeadlineMiddleware
from paceapi.integrations._decisions import tightest_decision, with_headers
from paceapi.integrations._limit import ConnectionLimit
from paceapi.integrations._places_middleware import ConcurrencyLimitMiddleware
from paceapi.integrations._shed import LoadSheddingMiddleware
from paceapi.keys import Key, client_ip
from paceapi.policies import CountPolicy, MissingKeyPolicy
from paceapi.ratelimit.limiter import Limiter
from paceapi.rates import Rate, RateLike

__all__ = [
    "CoalescingMiddleware",
    "ConcurrencyLimitMiddleware",
    "DeadlineMiddleware",
    "LoadSheddingMiddleware",
    "RateLimitMiddleware",
    "ResponseCacheMiddleware",
]


@final
class RateLimitMiddleware:
    """Apply one rate limit to every HTTP request of an app, before routing.

    ```python
    app = Starlette(
        routes=routes,
        middleware=[Middleware(RateLimitMiddleware, limiter=limiter, rates="100/minute")],
    )
    ```

    The limit is a single quota per caller across the whole app, because
    the middleware runs before routing. A request over the limit is rejected
    with `429`, a JSON body, `Retry-After`, and the limiter's rate limit
    headers. WebSockets pass through untouched.

    The middleware also adds the rate limit headers to the app's responses
    for requests that a limit counted, including a response an endpoint
    built itself, a streamed response and an error. The headers describe
    the limit the caller is closest to exhausting, whether it is this one
    or a limit on the route. A response that already carries rate limit
    headers keeps its own. None are added when no limit counted the
    request, when a failed store allowed it, or when the limiter's
    `header_style` is `None`.
    Without `rates`, that is all the middleware does:

    ```python
    app.add_middleware(RateLimitMiddleware, limiter=limiter)
    ```

    Starlette builds its middleware when the server first calls the app, so
    invalid arguments raise then. A server that waits for the app to start,
    such as `uvicorn --lifespan on`, refuses to start. With most servers'
    defaults the app starts and every request fails.

    Args:
        app: The app to wrap. Starlette passes this itself.
        limiter: The limiter that counts the requests.
        rates: The rate to enforce, or several, as [`Rate`][paceapi.rates.Rate]
            objects or strings such as `"100/minute"`. `None` enforces
            nothing.
        key: The key each request is counted against. It is called with the
            connection only, so it cannot be a key that depends on FastAPI's
            dependency injection. Defaults to the client address,
            [`client_ip`][paceapi.keys.client_ip].
        cost: How many units each request consumes.
        scope: The name of the bucket. Two limits on one app with the same
            rate and key need different scopes, or each request is counted
            twice against one quota.
        on_missing_key: What to do when the key returns `None` or an empty
            string. `"raise"` fails the request with
            [`MissingKeyError`][paceapi.errors.MissingKeyError]. `"skip"`
            bypasses the limit for that request.
        count: `"failures"` counts a request only if its response is an
            error, as a login throttle requires. The failure is counted
            before the response is sent. A caller with no failures remaining
            is rejected before the app runs.
        failures: The status codes that count as failures, such as
            `{401, 403}`. By default any status of 400 or above other than
            429.

    Raises:
        TypeError: If `limiter` is not a `Limiter`, `rates` is not a rate or
            a sequence of rates, the key needs more than the connection, an
            argument has the wrong type, or `count="failures"` is set
            without `rates`.
        ValueError: If the cost is negative or could never fit the rates,
            the scope is empty, `on_missing_key` or `count` is not a
            recognized value, or `failures` is given without
            `count="failures"` or contains anything other than error
            statuses.
        InvalidRateError: If a rate string cannot be parsed.
    """

    def __init__(  # noqa: PLR0913 - each option is independent and keyword-only
        self,
        app: ASGIApp,
        *,
        limiter: Limiter,
        rates: RateLike | Sequence[RateLike] | None = None,
        key: Key = client_ip,
        cost: int = 1,
        scope: str = "app",
        on_missing_key: MissingKeyPolicy = "raise",
        count: CountPolicy = "all",
        failures: Collection[int] | None = None,
    ) -> None:
        self._app = app
        self._limit = ConnectionLimit(
            limiter,
            _several(rates),
            key=key,
            cost=cost,
            on_missing_key=on_missing_key,
            count=count,
            failures=failures,
        )
        self._scope = _bucket_name(scope)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Handle one ASGI connection."""
        limiter = self._limit.limiter
        if scope["type"] != "http" or not limiter.enabled:
            await self._app(scope, receive, send)
            return
        # Limits further in record their decisions on the request's state.
        # It has to exist before they run, to still be here afterwards.
        scope.setdefault("state", {})
        connection = HTTPConnection(scope)
        counted = await self._limit.count(connection, self._scope)
        decision = None if counted is None else counted.decision
        if decision is not None and not decision.allowed:
            denied = self._limit.denied(decision)
            # The app's own error handlers sit inside this middleware and
            # never see this, so the response is made here. It is the one
            # FastAPI makes for a limit on a route.
            response = JSONResponse({"detail": denied.detail}, denied.status_code, denied.headers)
            await response(scope, receive, send)
            return
        style = limiter.header_style
        # A limiter that sends no headers records nothing either. Another
        # limiter's headers further in must not be held back by it.
        if style is not None and decision is not None:
            self._limit.record(connection, decision)

        async def watching(message: Message) -> None:
            # Whatever made the response, and whether or not it is an error,
            # it starts here. The headers describe the limit the caller is
            # closest to.
            if message["type"] == "http.response.start":
                tightest = None if style is None else tightest_decision(connection)
                if style is not None and tightest is not None:
                    message = with_headers(message, style.headers(tightest))
                if counted is not None:
                    # A failure is counted before its caller hears of it, so
                    # that their next request finds it counted.
                    await counted.finished(message["status"])
            await send(message)

        try:
            await self._app(scope, receive, watching)
        except Exception as error:
            # An error nothing handled, which the server answers with a 500.
            # One raised after the response started changes nothing, and a
            # request that was cancelled is not told to the limit at all.
            if counted is not None:
                await counted.finished(failed_with(error))
            raise


# The arguments below are typed loosely on purpose: these guard callers the
# type checker never saw.


def _bucket_name(scope: object) -> str:
    if not isinstance(scope, str):
        msg = f"scope must be text that names the bucket; got {scope!r}."
        raise TypeError(msg)
    check_scope(scope)
    return scope


def _several(rates: object) -> Sequence[object]:
    """Read the middleware's `rates`: nothing, one rate, or several."""
    if rates is None:
        return ()
    if isinstance(rates, (Rate, str)):
        return (rates,)
    if not isinstance(rates, Sequence) or not rates:
        msg = f"rates must be a rate, such as '100/minute', or a list of them; got {rates!r}."
        raise TypeError(msg)
    return cast("Sequence[object]", rates)
