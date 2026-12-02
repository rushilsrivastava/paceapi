"""So many requests in flight for a whole app."""

from typing import cast, final

from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from paceapi.errors import MissingKeyError
from paceapi.integrations._places import named, nobody, skips
from paceapi.keys import Key, resolve, takes_connection
from paceapi.policies import MissingKeyPolicy
from paceapi.traffic.concurrency import ConcurrencyLimit
from paceapi.traffic.exceeded import ConcurrencyLimitExceeded


@final
class ConcurrencyLimitMiddleware:
    """Allow only so many HTTP requests in flight across a whole app.

    ```python
    busy = ConcurrencyLimit(100, wait=0.5)
    app.add_middleware(ConcurrencyLimitMiddleware, limit=busy)
    ```

    A place is taken before the app is reached and let go when the app is
    done with the request: after the last byte of its response, and after
    any background task. A request there is no place for is answered 503
    with a JSON body and `Retry-After`. WebSockets pass straight through.

    The places are for the whole app, because the middleware runs before
    any route is chosen. For one route, put
    [`ConcurrencyLimit.held`][paceapi.traffic.concurrency.ConcurrencyLimit.held]
    on its endpoint.

    Args:
        app: The app to wrap. Starlette passes this itself.
        limit: The limit that hands out the places.
        key: Whose place a request takes, where each caller has places of
            their own. It is called with the connection and nothing else,
            so it cannot be a key that depends on FastAPI's injection.
            `None` means one lot of places for everyone.
        on_missing_key: What to do with a request the key names nobody
            for, as [`client_ip`][paceapi.keys.client_ip] does behind a
            Unix socket. `"raise"` fails it with
            [`MissingKeyError`][paceapi.errors.MissingKeyError], so that
            the limit is never switched off unnoticed. `"skip"` lets it
            by, with no place taken.

    Raises:
        TypeError: If `limit` is not a `ConcurrencyLimit`, or the key is
            not one that can be called with the connection alone.
        ValueError: If `on_missing_key` is not a known choice.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        limit: ConcurrencyLimit,
        key: Key | None = None,
        on_missing_key: MissingKeyPolicy = "raise",
    ) -> None:
        self._app = app
        self._limit = _a_limit(limit)
        self._key = _a_key(key)
        self._skip = skips(on_missing_key)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Handle one ASGI connection."""
        if scope["type"] != "http" or not self._limit.enabled:
            await self._app(scope, receive, send)
            return
        whose: str | None = None
        if self._key is not None:
            found = cast("object", await resolve(self._key, HTTPConnection(scope)))
            whose = named(found, "ConcurrencyLimitMiddleware")
            if whose is None:
                # About nobody: a place of nobody's would be shared by all of them.
                if not self._skip:
                    raise MissingKeyError(nobody("ConcurrencyLimitMiddleware"))
                await self._app(scope, receive, send)
                return
        place = await self._limit.acquire(whose)
        if place is None:
            # The app's own error handlers sit inside this middleware and never see
            # this, so the response is made here. It is the one FastAPI makes of the
            # error an endpoint's limit raises.
            denied = ConcurrencyLimitExceeded(self._limit)
            response = JSONResponse({"detail": denied.detail}, denied.status_code, denied.headers)
            await response(scope, receive, send)
            return
        try:
            await self._app(scope, receive, send)
        finally:
            place.release()


def _a_limit(given: object) -> ConcurrencyLimit:
    if not isinstance(given, ConcurrencyLimit):
        msg = f"limit must be a ConcurrencyLimit, such as ConcurrencyLimit(100); got {given!r}."
        raise TypeError(msg)
    return given


def _a_key(given: object) -> Key | None:
    if given is None:
        return None
    if not callable(given):
        msg = f"key must be a key, something to call with the connection; got {given!r}."
        raise TypeError(msg)
    key = cast("Key", given)
    if not takes_connection(key):
        name = getattr(key, "__name__", repr(key))
        msg = (
            f"The key {name} needs more than the connection, and here a key is called with "
            "the connection alone. A key that takes other parameters is resolved by FastAPI: "
            "put ConcurrencyLimit.held on the endpoint, with key= naming one of its arguments."
        )
        raise TypeError(msg)
    return key
