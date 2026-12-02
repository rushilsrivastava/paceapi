"""Requests for the same thing at the same moment, answered by one: `CoalescingMiddleware`."""

import asyncio
from collections.abc import Sequence
from typing import NamedTuple, cast, final

from starlette.datastructures import Headers
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from paceapi.integrations._held import Held
from paceapi.integrations._kept_responses import all_of, may_be_kept


class _Shared(NamedTuple):
    """A response to send to everyone who asked for it together."""

    response: Response
    asked: Headers
    """The headers of the request it was made for."""
    depends_on: tuple[str, ...]
    """The request headers its own `Vary` names."""


@final
class _Asking:
    """A request the app is answering, and the requests waiting to be sent its response."""

    __slots__ = ("decided", "waiting")

    def __init__(self, decided: "asyncio.Future[_Shared | None]") -> None:
        self.decided = decided
        self.waiting = 0


@final
class CoalescingMiddleware:
    """Answer requests for the same thing at the same moment with one call to the app.

    ```python
    app.add_middleware(CoalescingMiddleware)
    ```

    While a GET is being answered, another GET for the same thing waits
    for it, and is sent the same response: its status, headers and
    bytes. A hundred requests for one slow page cost the app one.
    Nothing is kept: once the response is out, the next request reaches
    the app again. Whatever the app puts on a response for one request
    alone, a request id for one, is the first request's on them all.

    Two requests are for the same thing when they ask for the same
    scheme, host, path and query, and carry the same values in the
    headers named in `credentials` and `vary`. So one caller's requests
    are answered by one another, and never by another caller's.

    **It knows a caller only by those headers.** If your app tells
    callers apart by anything else, an `X-API-Key` header for one, give
    `credentials` the whole list, that header and the two: what you give
    takes the place of the default. A caller told apart by address, or
    by a client certificate, cannot be seen from here at all: keep such
    routes out of this.

    **A request that waits is not answered by the app.** Nothing in the
    app sees it: not the route's dependencies, not a limit on the route,
    which counts the one request that reached it. And it is sent what
    the app read for the first request, which can be older than itself by
    as long as the first has been in flight: a request that comes just
    after a write can be sent what was read just before it. Where a read
    must see every write before it, keep the route out of this.

    Only a response the response cache would keep is shared: one that
    succeeded, sets no cookie, and does not say `no-store` or
    `no-cache`, nor `private` unless the request carried one of the
    `credentials`. It has to say how long it is, in `Content-Length`,
    and be no longer than `max_body`: one that does not say is taken for
    a stream, and passed on as it comes. If it names request headers in
    a `Vary` of its own, it is sent only to a request that carries the
    same values in them. Whoever is waiting for a response that turns
    out not to be shared asks the app itself, at once. So does everyone
    when the first request fails or is cancelled before its response is
    whole.

    A response is held only while someone is waiting for it, and until
    its last byte. With nobody waiting, it is passed on as it comes.

    To do this for some routes and not others, give those routes an app
    of their own and mount it, or give a Starlette `Route` or `Mount`
    this as its `middleware`.

    Args:
        app: The app to wrap.
        vary: Request headers the responses depend on.
        credentials: The request headers that say who a request is from,
            all of them: the list takes the place of the default.
        max_body: The longest body, in bytes, that is held and shared.

    Raises:
        TypeError: If an option is of the wrong kind.
        ValueError: If `max_body` is less than 1.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        vary: Sequence[str] = (),
        credentials: Sequence[str] = ("Authorization", "Cookie"),
        max_body: int = 1_048_576,
    ) -> None:
        self._app = app
        self._credentials = _header_names("credentials", credentials)
        self._told_by = (*_header_names("vary", vary), *self._credentials)
        self._most = _whole_bytes(max_body)
        self._asking: dict[tuple[object, ...], _Asking] = {}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Answer a request with the response another is being sent, or pass it on to the app."""
        if scope["type"] != "http" or scope["method"] != "GET":
            await self._app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        if headers.get("content-length", "0") != "0" or "transfer-encoding" in headers:
            # A GET with a body: what it asks for is not all in its address and headers.
            await self._app(scope, receive, send)
            return
        what = (
            # What one event loop is waiting on cannot be waited on from another, as a
            # second thread's test client has: each loop's requests are among themselves.
            asyncio.get_running_loop(),
            scope.get("scheme", "http"),
            headers.get("host", "").lower(),
            scope.get("root_path", ""),
            scope["path"],
            scope.get("query_string", b""),
            *(tuple(headers.getlist(name)) for name in self._told_by),
        )
        asking = self._asking.get(what)
        if asking is None:
            await self._first(what, headers, scope, receive, send)
            return
        asking.waiting += 1
        try:
            # Shielded: a request that stops waiting takes nothing from the others.
            shared = await asyncio.shield(asking.decided)
        finally:
            asking.waiting -= 1
        if shared is None or not _for(shared, headers):
            await self._app(scope, receive, send)
            return
        await shared.response(scope, receive, send)

    async def _first(
        self, what: tuple[object, ...], headers: Headers, scope: Scope, receive: Receive, send: Send
    ) -> None:
        """Pass a request on to the app, and share its response with whoever asks meanwhile."""
        asking = _Asking(asyncio.get_running_loop().create_future())
        self._asking[what] = asking
        carried = any(name in headers for name in self._credentials)
        depends_on: list[str] = []

        def decide(shared: _Shared | None) -> None:
            if not asking.decided.done():
                # From here on a request for the same thing begins again: it is no
                # longer in flight, whatever is still being sent of it.
                del self._asking[what]
                asking.decided.set_result(shared)

        def passed(start: Message) -> Message:
            decide(None)
            return start

        def worth_holding(start: Message, read: Sequence[tuple[str, str]]) -> bool:
            depends_on[:] = _named(all_of(read, "vary"))
            return (
                asking.waiting > 0
                and not start.get("trailers")
                and self._short_enough(all_of(read, "content-length"))
                and "*" not in depends_on
                and may_be_kept(start["status"], read, for_one=carried, varying=depends_on)
            )

        async def whole(response: Response) -> None:
            decide(_Shared(response, headers, tuple(depends_on)))
            await response(scope, receive, send)

        held = Held(send, self._most, passed, worth_holding, whole)
        try:
            await self._app(scope, receive, held.send)
            await held.over()
        finally:
            decide(None)  # it ended with no response to share: the others ask for themselves

    def _short_enough(self, lengths: Sequence[str]) -> bool:
        """Whether a response says how long it is, and is no longer than is held."""
        if len(lengths) != 1:
            return False
        (length,) = lengths
        return length.isascii() and length.isdigit() and int(length) <= self._most


def _for(shared: _Shared, headers: Headers) -> bool:
    """Whether a response made for one request is one for another that asked for the same."""
    return all(headers.getlist(name) == shared.asked.getlist(name) for name in shared.depends_on)


def _named(lines: Sequence[str]) -> list[str]:
    """The names in a response's `Vary`, in lower case."""
    return [name.strip().lower() for line in lines for name in line.split(",") if name.strip()]


def _header_names(what: str, given: object) -> tuple[str, ...]:
    described = f"{what} must be a list of header names; got {given!r}."
    if isinstance(given, str) or not isinstance(given, Sequence):
        raise TypeError(described)
    names = cast("Sequence[object]", given)
    if not all(isinstance(name, str) for name in names):
        raise TypeError(described)
    return tuple(cast("Sequence[str]", names))


def _whole_bytes(given: object) -> int:
    if isinstance(given, bool) or not isinstance(given, int):
        msg = f"max_body must be a whole number of bytes; got {given!r}."
        raise TypeError(msg)
    if given < 1:
        msg = f"max_body must be at least 1; got {given!r}."
        raise ValueError(msg)
    return given
