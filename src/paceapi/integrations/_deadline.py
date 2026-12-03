"""A deadline held over an endpoint: what `Deadline.enforced` does. Nothing here needs FastAPI."""

import asyncio
import functools
import inspect
from collections.abc import Callable, Coroutine
from typing import cast, final

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from starlette.websockets import WebSocket

from paceapi._deadlines import under
from paceapi._signatures import evaluated
from paceapi.integrations._endpoints import is_async_endpoint
from paceapi.traffic.deadline import Deadline
from paceapi.traffic.exceeded import DeadlineExceeded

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
    # What a decorator below made of an endpoint is async whatever the endpoint is: a held
    # place, or a kept response, runs one that is not in a thread.
    if not (is_async_endpoint(endpoint) and is_async_endpoint(_beneath(endpoint))):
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


def _beneath(endpoint: object) -> object:
    """The function under every decorator and `functools.partial` around an endpoint."""
    while True:
        inner: object = endpoint
        if isinstance(inner, functools.partial):
            inner = cast("object", inner.func)
        inner = inspect.unwrap(cast("Callable[..., object]", inner))
        if inner is endpoint:
            return inner
        endpoint = inner


@final
class DeadlineMiddleware:
    """Give every HTTP request of an app only so long before its response starts.

    ```python
    app.add_middleware(DeadlineMiddleware, deadline=Deadline(10))
    ```

    The time runs from when the request reaches the app to when the app
    starts its response. An app that has not started by then is cancelled,
    and the caller is answered 504 with a JSON body. That is everything
    the app does for the request, the dependencies of its route included:
    a limit whose store has hung is stopped as well, and the stop counts
    against that store.

    Once a response has started, its status has gone out and nothing can
    take it back, so the deadline is over: a streamed body takes as long
    as it takes. WebSockets pass straight through, and so does the app's
    lifespan.

    An app that catches the cancellation and answers all the same is not
    heard: its caller is told 504 once the app has let go, and what it
    sent is dropped. And on Starlette before 1.0, with this outside a
    `BaseHTTPMiddleware`, a dependency that yields has its exit cancelled
    at its first `await` when a request is stopped: put this inside such
    middleware, or keep what must finish out of a dependency's exit.

    Args:
        app: The app to wrap. Starlette passes this itself.
        deadline: How long a request has.

    Raises:
        TypeError: If `deadline` is not a `Deadline`.
    """

    def __init__(self, app: ASGIApp, *, deadline: Deadline) -> None:
        self._app = app
        self._deadline = _a_deadline(deadline)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Handle one ASGI connection."""
        deadline = self._deadline
        if scope["type"] != "http" or not deadline.enabled:
            await self._app(scope, receive, send)
            return
        running = asyncio.timeout(deadline.seconds)
        missed = False

        async def watching(message: Message) -> None:
            nonlocal missed
            if missed or running.expired() or _overdue(running):
                # Too late: its caller is being told 504, and cannot be told this as well.
                # An app that caught the cancellation and answers all the same ends up
                # here. So does a response that starts after its time by the clock, in
                # the turn of the loop in which the timer would have said so.
                missed = True
                return
            if message["type"] == "http.response.start":
                running.reschedule(None)  # it has started: the deadline is over
            await send(message)

        try:
            async with running:
                with under(running):
                    await self._app(scope, receive, watching)
        except TimeoutError:
            if not running.expired():
                raise  # a timeout of the app's own, which is its to answer for
        if missed or running.expired():
            # The app's own error handlers sit inside this middleware and never see
            # this, so the response is made here, as FastAPI makes it of the error.
            late = DeadlineExceeded(deadline)
            await JSONResponse({"detail": late.detail}, late.status_code)(scope, receive, send)


def _overdue(running: asyncio.Timeout) -> bool:
    """Whether a deadline's time is up by the clock, whether or not its timer has run."""
    when = running.when()
    return when is not None and asyncio.get_running_loop().time() >= when


def _a_deadline(given: object) -> Deadline:
    if not isinstance(given, Deadline):
        msg = f"deadline must be a Deadline, such as Deadline(5); got {given!r}."
        raise TypeError(msg)
    return given
