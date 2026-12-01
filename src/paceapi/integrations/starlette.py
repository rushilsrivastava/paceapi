"""Starlette integration: a limit for the whole app, as ASGI middleware.

This module needs nothing but Starlette, so it works in an app with no
FastAPI in it, and in a FastAPI app as well.
"""

from collections.abc import Sequence
from typing import cast, final

from starlette.datastructures import MutableHeaders
from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from paceapi.errors import MissingKeyError
from paceapi.integrations._checks import (
    check_cost,
    check_fits,
    check_missing_key_policy,
    check_scope,
)
from paceapi.integrations._decisions import is_tightest_so_far, nobody, tightest_decision
from paceapi.keys import ClientIP, Key, client_ip, resolve, takes_connection
from paceapi.ratelimit.exceeded import RateLimitExceeded
from paceapi.ratelimit.limiter import Limiter, MissingKeyPolicy
from paceapi.rates import Rate, RateLike, as_rate
from paceapi.stores.limiting import Decision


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
        self._limiter = _a_limiter(limiter)
        self._rates = _rates(limit)
        self._key = _connection_key(key)
        if callable(cost):
            msg = (
                "cost must be a whole number here. A cost that depends on the request is "
                "resolved by FastAPI, so use it with Limiter.limit() on a route."
            )
            raise TypeError(msg)
        check_cost(cost)
        check_missing_key_policy(on_missing_key)
        if self._rates:
            check_fits(cost, self._rates)
        self._cost = cost
        self._scope = _bucket_name(scope)
        self._skip_missing_key = on_missing_key == "skip"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Handle one ASGI connection."""
        if scope["type"] != "http" or not self._limiter.enabled:
            await self._app(scope, receive, send)
            return
        # Limits further in record their decisions on the request's state.
        # It has to exist before they run, to still be here afterwards.
        scope.setdefault("state", {})
        connection = HTTPConnection(scope)
        style = self._limiter.headers
        decision = await self._count(connection) if self._rates else None
        if decision is not None and not decision.allowed:
            headers = {} if style is None else dict(style.headers(decision))
            denied = RateLimitExceeded(decision, headers=headers)
            # The app's own error handlers sit inside this middleware and
            # never see this, so the response is made here. It is the one
            # FastAPI makes for a limit on a route.
            response = JSONResponse({"detail": denied.detail}, denied.status_code, denied.headers)
            await response(scope, receive, send)
            return
        if decision is not None:
            is_tightest_so_far(connection, decision)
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

    async def _count(self, connection: HTTPConnection) -> Decision | None:
        """Count the request, or return `None` if the limit does not apply to it."""
        identity = await resolve(self._key, connection)
        # A blank key names nobody, just as `None` does.
        if identity is None or not identity.strip():
            if self._skip_missing_key:
                return None
            by_address = isinstance(self._key, ClientIP)
            raise MissingKeyError(nobody(self._scope, by_address=by_address))
        return await self._limiter.hit(identity, *self._rates, cost=self._cost, scope=self._scope)


# The arguments below are typed loosely on purpose: these guard callers the
# type checker never saw.


def _a_limiter(limiter: object) -> Limiter:
    if not isinstance(limiter, Limiter):
        msg = f"limiter must be a Limiter; got {limiter!r}."
        raise TypeError(msg)
    return limiter


def _bucket_name(scope: object) -> str:
    if not isinstance(scope, str):
        msg = f"scope must be text that names the bucket; got {scope!r}."
        raise TypeError(msg)
    check_scope(scope)
    return scope


def _rates(limit: object) -> tuple[Rate, ...]:
    """Read the `limit` argument: nothing, one rate, or several."""
    if limit is None:
        return ()
    several = [limit] if isinstance(limit, (Rate, str)) else limit
    if not isinstance(several, Sequence) or not several:
        msg = f"limit must be a rate, such as '100/minute', or a list of them; got {limit!r}."
        raise TypeError(msg)
    return tuple(dict.fromkeys(as_rate(rate) for rate in cast("Sequence[RateLike]", several)))


def _connection_key(candidate: object) -> Key:
    """Refuse a key that could not be called with the connection alone."""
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
        raise TypeError(msg)
    return key
