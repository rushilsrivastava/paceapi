"""App-wide load shedding: `LoadSheddingMiddleware`."""

from typing import cast, final

from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from paceapi.keys import Key, not_read, resolve, takes_connection
from paceapi.traffic.exceeded import Overloaded
from paceapi.traffic.shed import LoadShedder


@final
class LoadSheddingMiddleware:
    """Reject lower-priority requests while an app is overloaded.

    ```python
    shedder = LoadShedder({"anonymous": 0.5, "free": 0.8}, max_in_flight=200, max_lag=0.25)
    app.add_middleware(LoadSheddingMiddleware, shedder=shedder, priority=plan)
    ```

    Every HTTP request counts as in flight from when it reaches the app
    until the app has finished it: after the last byte of its response,
    and after any background task. A response that never ends, such as an
    event stream, is in flight for as long as it lasts. Before the app
    runs, `priority` classifies the request, and a request whose class is
    being shed is rejected with `503`, a JSON body and `Retry-After`. The
    rejection costs the app nothing, by design: a request has to be shed
    before any work is done for it. WebSockets pass through untouched,
    and are not counted.

    - **Place it outermost:** A request is then shed before any other
      layer has done work for it. With `add_middleware`, add it last.
      Inside `RateLimitMiddleware`, a shed request has already been
      counted against its caller, and with `count="failures"` its 503
      counts as a failure. Inside `ConcurrencyLimitMiddleware`, it has
      waited for a slot first.
    - **What goes outside it:** Only two things belong outside it:
      whatever `priority` reads from, which is authentication middleware
      if the class comes from `scope["user"]`, and CORS middleware,
      without which a browser cannot read the 503.
    - **`priority` returns a class name:** It is a function of your own.
      The built-in rate limit keys are not suitable: `client_ip` and
      `RequestHeader` return per-caller identifiers, never a class name
      you assigned a threshold to. A key that returns anything other than
      a `str` or `None` fails the request with a `TypeError`.

    Args:
        app: The app to wrap. Starlette passes this itself.
        shedder: The shedder that measures load and defines which classes
            are shed at which threshold.
        priority: Classifies a request: a key, called with the connection
            only, that returns the class name. A request it returns `None`
            for, or a name the shedder does not list, is never shed. It is
            called for every request, before anything is counted or shed:
            limit it to what the request carries, and do not wait on
            anything in it.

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
        raise TypeError(msg + not_read(key))
    return key
