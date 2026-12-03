"""A place held for a request: what `ConcurrencyLimit.held` does.

Nothing here needs FastAPI. A place is taken before the endpoint is called
and let go when its response has been sent, which a dependency cannot do
on every FastAPI this supports: an older one runs a dependency's exit
before the response is sent, and a newer one after.
"""

import asyncio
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
from paceapi.errors import MissingKeyError
from paceapi.integrations._endpoints import is_async_endpoint
from paceapi.integrations._threads import in_a_thread
from paceapi.policies import MissingKeyPolicy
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

    A response an endpoint returned is not always sent. A decorator above
    may answer with one of its own, and whatever runs between the endpoint
    and the sending may fail. So `done` is also called when nobody has
    this any more.
    """

    def __init__(self, inner: Response, done: Callable[[], None]) -> None:
        # Nothing of its own but these: the rest is the response's. What kind it is
        # has to be put here, since `Response` has a kind of its own that would hide it.
        vars(self).update(
            _inner=inner, _done=done, media_type=inner.media_type, charset=inner.charset
        )

    def __getattr__(self, name: str) -> object:
        try:
            inner = vars(self)["_inner"]
        except KeyError:  # asked before it has a response, as a copy of it is
            raise AttributeError(name) from None
        return cast("object", getattr(inner, name))

    def __setattr__(self, name: str, value: object) -> None:
        setattr(vars(self)["_inner"], name, value)

    def __del__(self) -> None:
        done = cast("Callable[[], None] | None", vars(self).get("_done"))
        if done is not None:
            done()  # dropped unsent: letting go a second time does nothing

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Send the response, and say so when it is over."""
        inner = cast("Response", vars(self)["_inner"])
        done = cast("Callable[[], None]", vars(self)["_done"])
        try:
            await inner(scope, receive, send)
        finally:
            done()


def held(
    limit: ConcurrencyLimit, *, key: Key | None, on_missing_key: MissingKeyPolicy
) -> HeldEndpoint:
    """Make the decorator that `ConcurrencyLimit.held` returns.

    Raises:
        TypeError: If `key` is neither the name of an argument nor a function.
        ValueError: If `on_missing_key` is not a known choice.
    """
    _a_key(key)
    skip = skips(on_missing_key)

    def decorate(given: object) -> Callable[..., object]:
        endpoint = _a_function(given)
        owner: str = getattr(endpoint, "__name__", type(endpoint).__name__)
        own = evaluated(endpoint)
        _an_endpoint(endpoint, own, owner)
        whose = None if key is None else chosen("key", key, own, owner)
        is_async = is_async_endpoint(endpoint)

        @functools.wraps(endpoint)
        async def wrapper(*args: object, **kwargs: object) -> object:
            if not limit.enabled:
                return await _call(endpoint, args, kwargs, is_async=is_async)
            name: str | None = None
            if whose is not None:
                name = named(whose(arguments(own, args, kwargs)), f"{owner}()")
                if name is None:
                    # About nobody: a place of nobody's would be shared by all of them.
                    if not skip:
                        raise MissingKeyError(nobody(f"the concurrency limit on {owner}()"))
                    return await _call(endpoint, args, kwargs, is_async=is_async)
            place = await limit.acquire(name)
            if place is None:
                raise ConcurrencyLimitExceeded(limit)
            made = await _holding(endpoint, args, kwargs, place.release, is_async=is_async)
            if isinstance(made, Response):
                # Held until it has been sent, or until the request is over without it.
                return Sent(made, at_the_latest(place.release))
            # A value: FastAPI makes the response of it, after this has returned.
            place.release()
            return made

        vars(wrapper)["__signature__"] = own
        return wrapper

    return cast("HeldEndpoint", decorate)


def at_the_latest(let_go: Callable[[], None]) -> Callable[[], None]:
    """Let a place go when asked, or at the latest when the task the request runs in is over.

    A response an endpoint returned is not always sent: a dependency fails as it
    closes, or the request is cancelled just then, and nothing ever calls it.
    """
    # Inside a coroutine there is always a task: the one the request runs in.
    task = cast("asyncio.Task[object]", asyncio.current_task())

    def over(_: object = None) -> None:
        let_go()
        task.remove_done_callback(over)

    task.add_done_callback(over)
    return over


async def _holding(
    endpoint: Callable[..., object],
    args: tuple[object, ...],
    kwargs: Mapping[str, object],
    let_go: Callable[[], None],
    *,
    is_async: bool,
) -> object:
    """Call an endpoint for a request that holds a place, let go if nothing comes of it."""
    if not is_async:
        # A thread works on when its request is stopped: the place is held for it.
        return await in_a_thread(endpoint, args, kwargs, let_go)
    try:
        return await cast("Awaitable[object]", endpoint(*args, **kwargs))
    except BaseException:
        let_go()
        raise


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


def named(found: object, where: str) -> str | None:
    """What a key gave, as the text a place is taken under, or `None` for nobody.

    Blank text names nobody, as `None` does.
    """
    if found is None:
        return None
    if isinstance(found, bool) or not isinstance(found, (str, int)):
        msg = (
            f"key gave a {type(found).__name__} for {where}, and a caller is named by text "
            "or a whole number."
        )
        raise TypeError(msg)
    name = str(found)
    return name if name.strip() else None


def nobody(of: str) -> str:
    """What to say of a request whose key named nobody."""
    return (
        f"The key of {of} named nobody for this request, so there was no one to hold a "
        'place for. Give it a key that names every caller, or pass on_missing_key="skip" '
        "if such requests are not to be limited."
    )


def skips(on_missing_key: object) -> bool:
    """Whether a request that names nobody is let by.

    Raises:
        ValueError: If it is neither choice.
    """
    if on_missing_key not in ("raise", "skip"):
        msg = f"on_missing_key must be 'raise' or 'skip', not {on_missing_key!r}."
        raise ValueError(msg)
    return on_missing_key == "skip"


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
