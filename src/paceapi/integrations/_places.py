"""A place held for a request: what `ConcurrencyLimit.held` does.

Nothing here needs FastAPI. A place is taken before the endpoint is called
and let go when its response has been sent, which a dependency cannot do
on every FastAPI this supports: an older one runs a dependency's exit
before the response is sent, and a newer one after.
"""

import functools
import inspect
from collections.abc import Awaitable, Callable, Mapping
from typing import cast, final

from starlette.concurrency import run_in_threadpool
from starlette.responses import Response
from starlette.types import Receive, Scope, Send
from starlette.websockets import WebSocket

from paceapi._signatures import evaluated
from paceapi.cache._declared import chosen
from paceapi.cache._keys import arguments
from paceapi.integrations._endpoints import is_async_endpoint
from paceapi.traffic.concurrency import ConcurrencyLimit, HeldEndpoint, Key
from paceapi.traffic.exceeded import ConcurrencyLimitExceeded


@final
class Sent(Response):
    """An endpoint's own response, which says when it has been sent.

    It stands in for the response an endpoint returned, and is that
    response in everything but one thing: once it has been sent, however
    that ends, `done` is called. Whatever is read from it or set on it,
    a background task for one, is read from or set on the response
    itself.
    """

    def __init__(self, inner: Response, done: Callable[[], None]) -> None:
        # Nothing of its own but these two: the rest is the response's.
        vars(self).update(_inner=inner, _done=done)

    def __getattr__(self, name: str) -> object:
        return cast("object", getattr(vars(self)["_inner"], name))

    def __setattr__(self, name: str, value: object) -> None:
        setattr(vars(self)["_inner"], name, value)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Send the response, and say so when it is over."""
        inner = cast("Response", vars(self)["_inner"])
        done = cast("Callable[[], None]", vars(self)["_done"])
        try:
            await inner(scope, receive, send)
        finally:
            done()


def held(limit: ConcurrencyLimit, *, key: Key | None) -> HeldEndpoint:
    """Make the decorator that `ConcurrencyLimit.held` returns.

    Raises:
        TypeError: If `key` is neither the name of an argument nor a function.
    """
    _a_key(key)

    def decorate(given: object) -> Callable[..., object]:
        endpoint = _a_function(given)
        owner: str = getattr(endpoint, "__name__", type(endpoint).__name__)
        own = evaluated(endpoint)
        _an_endpoint(endpoint, own, owner)
        whose = None if key is None else chosen("key", key, own, owner)
        is_async = is_async_endpoint(endpoint)

        @functools.wraps(endpoint)
        async def wrapper(*args: object, **kwargs: object) -> object:
            name: str | None = None
            if whose is not None:
                name = _named(whose(arguments(own, args, kwargs)), owner)
                if name is None:
                    # About nobody: a place of nobody's would be shared by all of them.
                    return await _call(endpoint, args, kwargs, is_async=is_async)
            place = await limit.take(name)
            if place is None:
                raise ConcurrencyLimitExceeded(limit)
            try:
                made = await _call(endpoint, args, kwargs, is_async=is_async)
            except BaseException:
                place.release()
                raise
            if isinstance(made, Response):
                return Sent(made, place.release)  # held until it has been sent
            # A value: FastAPI makes the response of it, after this has returned.
            place.release()
            return made

        vars(wrapper)["__signature__"] = own
        return wrapper

    return cast("HeldEndpoint", decorate)


async def _call(
    endpoint: Callable[..., object],
    args: tuple[object, ...],
    kwargs: Mapping[str, object],
    *,
    is_async: bool,
) -> object:
    if is_async:
        return await cast("Awaitable[object]", endpoint(*args, **kwargs))
    return await run_in_threadpool(endpoint, *args, **kwargs)


def _a_key(key: object) -> None:
    if key is not None and not isinstance(key, str) and not callable(key):
        msg = (
            "key must be the name of an argument or a function of arguments of the endpoint; "
            f"got a {type(key).__name__}."
        )
        raise TypeError(msg)


def _named(found: object, owner: str) -> str | None:
    """What a key gave, as the text a place is taken under, or `None` for nobody."""
    if found is None:
        return None
    if isinstance(found, bool) or not isinstance(found, (str, int)):
        msg = (
            f"key gave a {type(found).__name__} for {owner}(), and a caller is named by text "
            "or a whole number."
        )
        raise TypeError(msg)
    return str(found)


def _a_function(endpoint: object) -> Callable[..., object]:
    if inspect.isclass(endpoint) or not callable(endpoint):
        msg = f"held() goes on a function, the endpoint itself; got {endpoint!r}."
        raise TypeError(msg)
    return endpoint


def _an_endpoint(endpoint: object, signature: inspect.Signature, owner: str) -> None:
    """Refuse an endpoint whose response this cannot see the end of."""
    called: object = getattr(endpoint, "__call__", None)  # noqa: B004 - the method itself is wanted
    for function in (endpoint, called):
        if inspect.isasyncgenfunction(function) or inspect.isgeneratorfunction(function):
            msg = (
                f"{owner}() yields its response a piece at a time, and a place is held until "
                "a response has been sent. Return a StreamingResponse instead."
            )
            raise TypeError(msg)
    for parameter in signature.parameters.values():
        annotation: object = parameter.annotation
        if isinstance(annotation, type) and issubclass(annotation, WebSocket):
            msg = f"{owner}() is a WebSocket endpoint: it has no response to be sent."
            raise TypeError(msg)
