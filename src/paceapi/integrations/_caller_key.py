"""Who a request is from, as the key an app gave its cache says."""

from typing import TYPE_CHECKING, Final, final

from starlette.requests import HTTPConnection, Request

from paceapi._signatures import (
    declares_one_connection,
    takes_one_connection,
    unread_annotations,
)
from paceapi.keys import Key, parts, resolve

if TYPE_CHECKING:
    import inspect

CALLER: Final = "_pace_caller"
"""The parameter a wrapped endpoint is handed what FastAPI resolved the key as."""

_UNASKED: Final = object()
"""What stands for a key FastAPI was to resolve, in a call FastAPI did not make."""


@final
class CallerKey:
    """How one route asks the cache's `caller` key who a request is from.

    A key that says it takes the connection, by one parameter annotated
    `Request` or `HTTPConnection`, is called with the request. A key that
    names what FastAPI fills in is FastAPI's to resolve: it is added to
    what the route's wrapper says it takes, by keyword only and under a
    name no endpoint uses, as the request is, and taken out of the call
    again before the endpoint sees it.

    A key that might be either is refused. One written for FastAPI and
    called with the request reads the request as its own argument, and
    names every caller by it: an annotation that cannot be read where the
    route is decorated is no ground to call a key on.

    The answer is kept with the request, which is asked once: a response
    is looked for, kept and sent as one caller's. It is kept under a name
    of this route's own. An endpoint may call another cache's endpoint
    with its request, and that cache's key may name the caller otherwise.

    Attributes:
        parameters: What the route's wrapper is to say it takes for the
            key. Nothing, for a key that is called with the request.
    """

    def __init__(self, key: Key, owner: str) -> None:
        """Work out how a key is asked, for one route.

        Raises:
            TypeError: If the key does not say whether it takes the
                request or what FastAPI fills in.
        """
        self._key = key
        self._name: str = getattr(key, "__name__", repr(key))
        self._owner = owner
        self._kept_as = f"paceapi_caller_{id(self):x}"
        self.parameters: list[inspect.Parameter] = []
        each = parts(key)
        if all(declares_one_connection(part) for part in each):
            return
        if any(
            unread_annotations(part)
            or (takes_one_connection(part) and not declares_one_connection(part))
            for part in each
        ):
            msg = (
                f"The cache's caller key {self._name} does not say how it is called, so "
                f"{owner}() cannot be cached for each caller. A key the cache calls with the "
                "request takes one parameter, annotated `Request` or `HTTPConnection`, imported "
                "where the key is defined and not under `TYPE_CHECKING`. A key FastAPI resolves "
                "names what it needs with `Depends` or another FastAPI marker, in annotations "
                "that can be read when the route is decorated."
            )
            raise TypeError(msg)
        from paceapi.integrations._request_keys import asked  # noqa: PLC0415 - needs FastAPI

        self.parameters = asked(CALLER, key)

    async def ask(self, request: Request, kwargs: dict[str, object]) -> None:
        """Ask who a request is from, and keep the answer with the request.

        Args:
            request: The request.
            kwargs: The call's keyword arguments. What was added to them
                for the key is removed.

        Raises:
            TypeError: If the key is FastAPI's to resolve and the endpoint
                was not called by FastAPI, or the key returned something
                that is neither text nor `None`.
        """
        found: object
        if self.parameters:
            found = [kwargs.pop(each.name, _UNASKED) for each in self.parameters][-1]
            if found is _UNASKED:
                msg = (
                    f"The cache's caller key {self._name} needs more than the request, which "
                    f"FastAPI resolves, and {self._owner}() was not called by FastAPI. On an "
                    "endpoint FastAPI does not call, use a key that takes the request alone."
                )
                raise TypeError(msg)
        else:
            found = await resolve(self._key, request)
        if found is not None and not isinstance(found, str):
            msg = (
                "The cache's caller key must return text that names who a request is from, or "
                f"None, and {self._name} returned {type(found).__name__} for a request to "
                f"{self._owner}()."
            )
            raise TypeError(msg)
        # Blank text names nobody, as it does for a key in front of an app.
        setattr(request.state, self._kept_as, found if found and found.strip() else None)

    def named(self, request: HTTPConnection) -> str | None:
        """Who the key said a request is from, or `None` if it named nobody."""
        found: object = getattr(request.state, self._kept_as, None)
        return found if isinstance(found, str) else None
