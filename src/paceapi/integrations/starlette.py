"""Starlette integration: a limit for the whole app as middleware, or for one endpoint.

This module needs nothing but Starlette, so it works in an app with no
FastAPI in it. The middleware is for FastAPI apps as well.
"""

import functools
from collections.abc import Awaitable, Callable, Collection, Sequence
from typing import cast, final

from starlette.concurrency import run_in_threadpool
from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from paceapi.integrations._cache_middleware import ResponseCacheMiddleware
from paceapi.integrations._checks import check_scope, failed_with
from paceapi.integrations._coalescing import CoalescingMiddleware
from paceapi.integrations._deadline import DeadlineMiddleware
from paceapi.integrations._decisions import tightest_decision, with_headers
from paceapi.integrations._endpoints import connection_among, is_async_endpoint, named
from paceapi.integrations._limit import ConnectionLimit
from paceapi.integrations._places_middleware import ConcurrencyMiddleware
from paceapi.integrations._shed import LoadSheddingMiddleware
from paceapi.keys import Key, client_ip
from paceapi.ratelimit.limiter import CountPolicy, Limiter, MissingKeyPolicy
from paceapi.rates import Rate, RateLike

__all__ = [
    "CoalescingMiddleware",
    "ConcurrencyMiddleware",
    "DeadlineMiddleware",
    "LoadSheddingMiddleware",
    "PaceMiddleware",
    "ResponseCacheMiddleware",
    "limited",
]


@final
class PaceMiddleware:
    """Apply one rate limit to every HTTP request of an app, before routing.

    ```python
    app = Starlette(
        routes=routes,
        middleware=[Middleware(PaceMiddleware, limiter=limiter, limit="100/minute")],
    )
    ```

    The limit is one allowance for each caller across the whole app, because
    the middleware runs before any route is chosen. A request over it gets a
    429 with a JSON body, `Retry-After`, and the limiter's rate limit headers.
    WebSockets pass straight through.

    The middleware also puts the rate limit headers on every response the
    app sends, including one an endpoint built itself, a streamed one and an
    error. They describe the limit the caller is closest to, whether it is
    this one or a limit on the route. A response that already carries rate
    limit headers keeps its own. With no `limit` that is all the middleware
    does:

    ```python
    app.add_middleware(PaceMiddleware, limiter=limiter)
    ```

    Starlette makes its middleware when the server first calls the app, so
    a mistake in the arguments is raised then. A server that waits for the
    app to start, such as `uvicorn --lifespan on`, refuses to start. With
    most servers' defaults the app starts and every request fails.

    Args:
        app: The app to wrap. Starlette passes this itself.
        limiter: The limiter that counts.
        limit: The rate to enforce, or several, as [`Rate`][paceapi.rates.Rate]
            objects or text such as `"100/minute"`. `None` enforces nothing.
        key: Who each request is counted against. It is called with the
            connection and nothing else, so it cannot be a key that depends
            on FastAPI's injection. `None` means the caller's address,
            [`client_ip`][paceapi.keys.client_ip].
        cost: How much each request counts for.
        scope: The name of the bucket. Two limits on one app with the same
            rate and key need different scopes, or each request is counted
            twice against one allowance.
        on_missing_key: What to do when the key returns `None` or an empty
            string. `"error"` fails the request with
            [`MissingKeyError`][paceapi.errors.MissingKeyError]. `"skip"`
            means the limit does not apply to that request.
        count: `"failures"` counts a request only if its response is an
            error, as a login throttle wants. It is counted before the
            response is sent. A caller with no failures left is turned away
            before the app runs.
        failures: The statuses that are failures, such as `{401, 403}`. By
            default any status of 400 or above other than 429.

    Raises:
        TypeError: If `limiter` is not a limiter, `limit` is not a rate or
            several, the key needs more than the connection, an argument is
            of the wrong kind, or only failures are counted and there is no
            `limit`.
        ValueError: If the cost is negative or could never fit the rates,
            the scope is empty, `on_missing_key` or `count` is not a known
            choice, or `failures` is given without `count="failures"` or
            holds something other than error statuses.
        InvalidRateError: If a rate given as text cannot be read.
    """

    def __init__(  # noqa: PLR0913 - each option is independent and keyword-only
        self,
        app: ASGIApp,
        *,
        limiter: Limiter,
        limit: RateLike | Sequence[RateLike] | None = None,
        key: Key | None = None,
        cost: int = 1,
        scope: str = "app",
        on_missing_key: MissingKeyPolicy = "error",
        count: CountPolicy = "all",
        failures: Collection[int] | None = None,
    ) -> None:
        self._app = app
        self._limit = ConnectionLimit(
            limiter,
            _several(limit),
            key=client_ip if key is None else key,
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
        style = limiter.headers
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


def limited[**P](  # noqa: PLR0913 - the same independent options as a limit anywhere else
    limiter: Limiter,
    *rates: RateLike,
    key: Key | None = None,
    cost: int = 1,
    scope: str | None = None,
    on_missing_key: MissingKeyPolicy = "error",
    count: CountPolicy = "all",
    failures: Collection[int] | None = None,
) -> Callable[[Callable[P, Response | Awaitable[Response]]], Callable[P, Awaitable[Response]]]:
    """Limit one Starlette endpoint.

    ```python
    @limited(limiter, "10/second")
    async def search(request: Request) -> Response: ...
    ```

    It works on a function that takes the request, `async` or not, and on a
    method of an `HTTPEndpoint` class. A request over the limit raises
    [`RateLimitExceeded`][paceapi.ratelimit.exceeded.RateLimitExceeded], which
    Starlette sends as a 429 and which your app can handle its own way. The
    others carry the limiter's rate limit headers.

    In a FastAPI app, use [`Limiter.limit`][paceapi.ratelimit.limiter.Limiter.limit]
    instead.

    Args:
        limiter: The limiter that counts.
        *rates: The rates to enforce, as [`Rate`][paceapi.rates.Rate] objects
            or text such as `"100/minute"`. At least one.
        key: Who each request is counted against. It is called with the
            request and nothing else. `None` means the caller's address,
            [`client_ip`][paceapi.keys.client_ip].
        cost: How much each request counts for.
        scope: By default each endpoint keeps a bucket of its own, named
            after the function. Give a scope to share one bucket between
            endpoints, or to keep apart endpoints that share a name because
            one function made them all.
        on_missing_key: What to do when the key returns `None` or an empty
            string: `"error"` fails the request with
            [`MissingKeyError`][paceapi.errors.MissingKeyError], and `"skip"`
            means the limit does not apply to it.
        count: `"failures"` counts a request only if it fails, whether the
            endpoint returns the error or raises it.
        failures: The statuses that are failures, such as `{401, 403}`. By
            default any status of 400 or above other than 429.

    Returns:
        A decorator. The endpoint it returns is always `async`; one that was
        not is still run on a worker thread.

    Raises:
        TypeError: If no rate is given, an argument is of the wrong kind, or
            the key needs more than the request.
        ValueError: If the cost is negative or could never fit the rates,
            the scope is empty, `on_missing_key` or `count` is not a known
            choice, or `failures` is given without `count="failures"` or
            holds something other than error statuses.
        InvalidRateError: If a rate given as text cannot be read.
    """
    if not rates:
        msg = "limited() needs at least one rate, such as '100/minute'."
        raise TypeError(msg)
    limit = ConnectionLimit(
        limiter,
        rates,
        key=client_ip if key is None else key,
        cost=cost,
        on_missing_key=on_missing_key,
        count=count,
        failures=failures,
    )
    check_scope(scope)

    def decorate(
        endpoint: Callable[P, Response | Awaitable[Response]],
    ) -> Callable[P, Awaitable[Response]]:
        name, bucket = named(endpoint, scope)
        if is_async_endpoint(endpoint):
            run = cast("Callable[P, Awaitable[Response]]", endpoint)
        else:
            # As Starlette would have run it, had it not been wrapped.
            run = functools.partial(run_in_threadpool, cast("Callable[P, Response]", endpoint))

        @functools.wraps(endpoint)
        async def limited_endpoint(*args: P.args, **kwargs: P.kwargs) -> Response:
            connection = connection_among(name, args, kwargs)
            counted = await limit.count(connection, bucket)
            if counted is None:
                return await run(*args, **kwargs)
            limit.record(connection, counted.decision)
            if not counted.decision.allowed:
                raise limit.denied(counted.decision)
            try:
                response = await run(*args, **kwargs)
            except Exception as error:
                await counted.finished(failed_with(error))
                raise
            # Typed as a response, but code the type checker never saw may
            # return something else, and must not fail after it has run.
            if isinstance(cast("object", response), Response):
                limit.describe(connection, response.headers)
                await counted.finished(response.status_code)
            return response

        return limited_endpoint

    return decorate


# The arguments below are typed loosely on purpose: these guard callers the
# type checker never saw.


def _bucket_name(scope: object) -> str:
    if not isinstance(scope, str):
        msg = f"scope must be text that names the bucket; got {scope!r}."
        raise TypeError(msg)
    check_scope(scope)
    return scope


def _several(limit: object) -> Sequence[object]:
    """Read the middleware's `limit`: nothing, one rate, or several."""
    if limit is None:
        return ()
    if isinstance(limit, (Rate, str)):
        return (limit,)
    if not isinstance(limit, Sequence) or not limit:
        msg = f"limit must be a rate, such as '100/minute', or a list of them; got {limit!r}."
        raise TypeError(msg)
    return cast("Sequence[object]", limit)
