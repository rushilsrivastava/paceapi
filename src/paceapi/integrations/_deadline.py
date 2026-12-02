"""A deadline held over an endpoint: what `Deadline.enforced` does. Nothing here needs FastAPI."""

import asyncio
import functools
import inspect
from collections.abc import Callable, Coroutine
from typing import cast

from starlette.websockets import WebSocket

from paceapi._deadlines import under
from paceapi._signatures import evaluated
from paceapi.integrations._endpoints import is_async_endpoint
from paceapi.traffic.exceeded import DeadlineExceeded
from paceapi.traffic.timeout import Deadline

type _Endpoint[**P, T] = Callable[P, Coroutine[object, object, T]]


def enforced[**P, T](deadline: Deadline) -> Callable[[_Endpoint[P, T]], _Endpoint[P, T]]:
    """Make the decorator that `Deadline.enforced` returns."""

    def decorate(given: _Endpoint[P, T]) -> _Endpoint[P, T]:
        endpoint = cast("_Endpoint[P, T]", _an_endpoint(given))

        @functools.wraps(endpoint)
        async def wrapper(*args: P.args, **kwargs: P.kwargs) -> T:
            if not deadline.enabled:
                return await endpoint(*args, **kwargs)
            running = asyncio.timeout(deadline.seconds)
            try:
                async with running:
                    with under(running):
                        return await endpoint(*args, **kwargs)
            except TimeoutError:
                if running.expired():
                    raise DeadlineExceeded(deadline) from None
                raise  # a timeout of the endpoint's own, which is its to answer for

        vars(wrapper)["__signature__"] = evaluated(endpoint)
        return wrapper

    return decorate


def _an_endpoint(endpoint: object) -> Callable[..., object]:
    """Refuse what a deadline cannot be held over."""
    if inspect.isclass(endpoint) or not callable(endpoint):
        msg = f"enforced() goes on a function, the endpoint itself; got {endpoint!r}."
        raise TypeError(msg)
    owner: str = getattr(endpoint, "__name__", type(endpoint).__name__)
    called: object = getattr(endpoint, "__call__", None)  # noqa: B004 - the method itself is wanted
    for function in (endpoint, called):
        if inspect.isasyncgenfunction(function) or inspect.isgeneratorfunction(function):
            msg = (
                f"{owner}() yields its response a piece at a time, and a deadline is on an "
                "endpoint returning. Return a StreamingResponse instead."
            )
            raise TypeError(msg)
    if not is_async_endpoint(endpoint):
        msg = (
            f"{owner}() is not async, and work in a thread cannot be stopped: its caller "
            "would be answered 504 while it ran on. Make it async, or leave the deadline off."
        )
        raise TypeError(msg)
    for parameter in evaluated(endpoint).parameters.values():
        annotation: object = parameter.annotation
        if isinstance(annotation, type) and issubclass(annotation, WebSocket):
            msg = f"{owner}() is a WebSocket endpoint: it has no response to be late with."
            raise TypeError(msg)
    return endpoint
