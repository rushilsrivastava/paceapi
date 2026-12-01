"""Starlette integration: a limit for the whole app as middleware, or for one endpoint.

This module needs nothing but Starlette, so it works in an app with no
FastAPI in it, and in a FastAPI app as well.
"""

import functools
import inspect
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import cast, final

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import MutableHeaders
from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from paceapi.integrations._checks import check_scope
from paceapi.integrations._decisions import is_tightest_so_far, tightest_decision
from paceapi.integrations._limit import ConnectionLimit
from paceapi.keys import Key, client_ip
from paceapi.ratelimit.limiter import Limiter, MissingKeyPolicy
from paceapi.rates import Rate, RateLike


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

    The middleware also puts the rate limit headers on every response,
    including one an endpoint built itself, a streamed one and an error. They
    describe the limit the caller is closest to, whether it is this one or a
    limit on the route. With no `limit` that is all the middleware does:

    ```python
    app.add_middleware(PaceMiddleware, limiter=limiter)
    ```

    Starlette makes its middleware when the app starts, so a mistake in the
    arguments stops the app from starting.

    Args:
        app: The app to wrap. Starlette passes this itself.
        limiter: The limiter that counts.
        limit: The rate to enforce, or several, as [`Rate`][paceapi.rates.Rate]
            objects or text such as `"100/minute"`. `None` enforces nothing.
        key: Who each request is counted against. It is called with the
            connection and nothing else, so it cannot be a key that depends
            on FastAPI's injection. Defaults to
            [`client_ip`][paceapi.keys.client_ip].
        cost: How much each request counts for.
        scope: The name of the bucket. Give two limits on one app different
            scopes, or they count against the same allowance.
        on_missing_key: What to do when the key returns `None` or an empty
            string. `"error"` fails the request with
            [`MissingKeyError`][paceapi.errors.MissingKeyError]. `"skip"`
            means the limit does not apply to that request.

    Raises:
        TypeError: If `limiter` is not a limiter, `limit` is not a rate or
            several, the key needs more than the connection, or an argument
            is of the wrong kind.
        ValueError: If the cost is negative or could never fit the rates,
            the scope is empty, or `on_missing_key` is not a known policy.
        InvalidRateError: If a rate given as text cannot be read.
    """

    def __init__(  # noqa: PLR0913 - each option is independent and keyword-only
        self,
        app: ASGIApp,
        *,
        limiter: Limiter,
        limit: RateLike | Sequence[RateLike] | None = None,
        key: Key = client_ip,
        cost: int = 1,
        scope: str = "app",
        on_missing_key: MissingKeyPolicy = "error",
    ) -> None:
        self._app = app
        self._limit = ConnectionLimit(
            limiter, _several(limit), key=key, cost=cost, on_missing_key=on_missing_key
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
        decision = await self._limit.count(connection, self._scope)
        if decision is not None and not decision.allowed:
            denied = self._limit.denied(decision)
            # The app's own error handlers sit inside this middleware and
            # never see this, so the response is made here. It is the one
            # FastAPI makes for a limit on a route.
            response = JSONResponse({"detail": denied.detail}, denied.status_code, denied.headers)
            await response(scope, receive, send)
            return
        if decision is not None:
            is_tightest_so_far(connection, decision)
        style = limiter.headers
        if style is None:
            await self._app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            # Whatever made the response, and whether or not it is an error,
            # it starts here. The headers describe the limit the caller is
            # closest to, and are left alone where a route already set them.
            if message["type"] == "http.response.start":
                tightest = tightest_decision(connection)
                if tightest is not None:
                    message.setdefault("headers", [])
                    present = MutableHeaders(scope=message)
                    for name, value in style.headers(tightest).items():
                        present.setdefault(name, value)
            await send(message)

        await self._app(scope, receive, send_with_headers)


def limited[**P](
    limiter: Limiter,
    *rates: RateLike,
    key: Key = client_ip,
    cost: int = 1,
    scope: str | None = None,
    on_missing_key: MissingKeyPolicy = "error",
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
            request and nothing else. Defaults to
            [`client_ip`][paceapi.keys.client_ip].
        cost: How much each request counts for.
        scope: By default each endpoint keeps a bucket of its own, named
            after the function. Give a scope to share one bucket between
            endpoints.
        on_missing_key: What to do when the key returns `None` or an empty
            string: `"error"` fails the request with
            [`MissingKeyError`][paceapi.errors.MissingKeyError], and `"skip"`
            means the limit does not apply to it.

    Returns:
        A decorator. The endpoint it returns is always `async`; one that was
        not is still run on a worker thread.

    Raises:
        TypeError: If no rate is given, an argument is of the wrong kind, or
            the key needs more than the request.
        ValueError: If the cost is negative or could never fit the rates,
            the scope is empty, or `on_missing_key` is not a known policy.
        InvalidRateError: If a rate given as text cannot be read.
    """
    if not rates:
        msg = "limited() needs at least one rate, such as '100/minute'."
        raise TypeError(msg)
    limit = ConnectionLimit(limiter, rates, key=key, cost=cost, on_missing_key=on_missing_key)
    check_scope(scope)

    def decorate(
        endpoint: Callable[P, Response | Awaitable[Response]],
    ) -> Callable[P, Awaitable[Response]]:
        name = str(getattr(endpoint, "__qualname__", "endpoint"))
        bucket = f"{endpoint.__module__}.{name}" if scope is None else scope
        is_async = inspect.iscoroutinefunction(endpoint)

        @functools.wraps(endpoint)
        async def limited_endpoint(*args: P.args, **kwargs: P.kwargs) -> Response:
            connection = _connection_among(name, args, kwargs)
            decision = await limit.count(connection, bucket)
            if decision is not None and not decision.allowed:
                raise limit.denied(decision)
            if is_async:
                response = await cast("Callable[P, Awaitable[Response]]", endpoint)(*args, **kwargs)
            else:
                # As Starlette would have run it, had it not been wrapped.
                blocking = cast("Callable[P, Response]", endpoint)
                response = await run_in_threadpool(blocking, *args, **kwargs)
            if decision is not None:
                limit.describe(connection, decision, response.headers)
            return response

        return limited_endpoint

    return decorate


def _connection_among(
    name: str, args: Sequence[object], kwargs: Mapping[str, object]
) -> HTTPConnection:
    """Find the request an endpoint was called with."""
    for value in (*args, *kwargs.values()):
        if isinstance(value, HTTPConnection):
            return cast("HTTPConnection", value)
    msg = (
        f"{name} was called without a request, so there is nobody to count. "
        "@limited is for Starlette endpoints, which are called with the request."
    )
    raise TypeError(msg)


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
