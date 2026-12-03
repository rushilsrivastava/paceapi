"""Turning away what matters least, for a whole app."""

from typing import cast, final

from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from paceapi.keys import Key, resolve, takes_connection
from paceapi.traffic.exceeded import Overloaded
from paceapi.traffic.shed import LoadShedder


@final
class LoadSheddingMiddleware:
    """Turn away the requests that matter least while an app has too much to do.

    ```python
    shedder = LoadShedder({"anonymous": 0.5, "free": 0.8}, max_in_flight=200, max_lag=0.25)
    app.add_middleware(LoadSheddingMiddleware, shedder=shedder, priority=plan)
    ```

    Every HTTP request is counted as in flight from when it reaches the
    app to when the app is done with it: after the last byte of its
    response, and after any background task. A response that never ends,
    a stream of events for one, is in flight for as long as it lasts.
    Before the app is reached, `priority` says what class the request is,
    and a request of a class that is being turned away is answered 503
    with a JSON body and `Retry-After`. It costs the app nothing, which is
    the point: what is turned away has to be told so before any work is
    done for it. WebSockets pass straight through, and are not counted.

    **Put it outermost**, so that a request is turned away before anything
    else has worked for it: with `add_middleware`, add it last. Inside
    `RateLimitMiddleware` a request that is turned away has already been
    counted against its caller, and where only failures are counted its
    503 is one. Inside `ConcurrencyLimitMiddleware` it has waited for a place
    first. Only two things belong outside it. Whatever `priority` reads
    from: authentication middleware, if the class comes from
    `scope["user"]`. And CORS middleware, or a browser is not shown the
    503.

    `priority` is a function of your own that gives the name of a class.
    The keys this library has for rate limits do not: `client_ip` and
    `RequestHeader` give what tells one caller from another, never a name
    you gave a share to. A key that gives anything but text or `None`
    fails the request with a `TypeError`.

    Args:
        app: The app to wrap. Starlette passes this itself.
        shedder: What tells load, and which classes are turned away at
            what share of it.
        priority: What class a request is: a key, called with the
            connection and nothing else, that gives the class's name. A
            request it gives `None` for, or a name the shedder was not
            given, is never turned away. It is called for every request,
            before anything is counted or turned away: keep it to what
            the request carries, and wait for nothing in it.

    Raises:
        TypeError: If `shedder` is not a `LoadShedder`, or `priority` is
            not a key that can be called with the connection alone.
    """

    def __init__(self, app: ASGIApp, *, shedder: LoadShedder, priority: Key) -> None:
        self._app = app
        self._shedder = _a_shedder(shedder)
        self._priority = _a_key(priority)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Handle one ASGI connection."""
        shedder = self._shedder
        if scope["type"] != "http" or not shedder.enabled:
            await self._app(scope, receive, send)
            return
        found = cast("object", await resolve(self._priority, HTTPConnection(scope)))
        if found is not None and not isinstance(found, str):
            msg = (
                f"priority gave {found!r} for LoadSheddingMiddleware, and a class is named by text."
            )
            raise TypeError(msg)
        place = shedder.admit(found)
        if place is None:
            # The app's own error handlers sit inside this middleware and never see
            # this, so the response is made here, as FastAPI makes it of the error.
            busy = Overloaded(shedder)
            response = JSONResponse({"detail": busy.detail}, busy.status_code, busy.headers)
            await response(scope, receive, send)
            return
        try:
            await self._app(scope, receive, send)
        finally:
            place.release()


def _a_shedder(given: object) -> LoadShedder:
    if not isinstance(given, LoadShedder):
        msg = f"shedder must be a LoadShedder; got {given!r}."
        raise TypeError(msg)
    return given


def _a_key(given: object) -> Key:
    if not callable(given):
        msg = f"priority must be a key, something to call with the connection; got {given!r}."
        raise TypeError(msg)
    key = cast("Key", given)
    if not takes_connection(key):
        name = getattr(key, "__name__", repr(key))
        msg = (
            f"The key {name} needs more than the connection, and here a key is called with "
            "the connection alone: a request is turned away before FastAPI has looked at it."
        )
        raise TypeError(msg)
    return key
