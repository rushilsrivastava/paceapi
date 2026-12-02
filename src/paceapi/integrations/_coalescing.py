"""Requests for the same thing at the same moment, answered by one: `CoalescingMiddleware`."""

import asyncio
import contextlib
import re
from collections.abc import Sequence
from contextvars import ContextVar
from typing import Final, cast, final

from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from paceapi.cache._http import directives
from paceapi.integrations._copies import Asking, Passing, Shared

_ANSWERING: Final[ContextVar[frozenset[tuple[object, ...]]]] = ContextVar(
    "paceapi_coalescing", default=frozenset()
)
"""What the code that is running now is the first request for."""

_A_NAME: Final = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
"""What a header's name is made of."""

_TERMS: Final = (
    "if-none-match",
    "if-modified-since",
    "if-match",
    "if-unmodified-since",
    "if-range",
    "range",
)
"""The headers a request asks on a condition with, or for a part of a thing with.

What answers one such request, a 304 or a part, does not answer a request
that asked without, and the whole thing does not answer one that asked with.
"""


@final
class CoalescingMiddleware:
    """Answer requests for the same thing at the same moment with one call to the app.

    ```python
    app.add_middleware(CoalescingMiddleware)
    ```

    While a GET is being answered, another GET for the same thing waits
    for it, and is sent a copy of the same response: its status, headers
    and bytes. A hundred requests for one slow page cost the app one.
    Nothing is kept: once the response is out, the next request reaches
    the app again.

    Two requests are for the same thing when they ask for the same
    scheme, host, path and query, come from the same `Origin`, and carry
    the same values in the headers named in `credentials` and `vary`.
    They also have to ask on the same terms: one that says what it has
    already, with `If-None-Match` or the like, or wants a part, with
    `Range`, is told from one that does not.

    **It knows a caller only by the headers in `credentials`.** Callers
    your app tells apart by those are never sent one another's
    responses. If it tells them apart by anything else, an `X-API-Key`
    header for one, or the `X-Forwarded-For` a proxy sets, give
    `credentials` the whole list, that header and the two: what you give
    takes the place of the default. A caller told apart by what is in no
    header, a client certificate or the address of the connection itself,
    is not seen here: keep such routes out of this.

    **A request that waits is not seen by the app.** Not by a route's
    dependencies, and not by a limit on the route, which counts the one
    request that reached it. What the app puts on a response for one
    request alone, a request id for one, is the first request's on every
    copy. A rate limit's headers are the exception: they are left off the
    copies, since whoever waited was not counted.

    **A request that waits can be sent what was read before a write.** It
    is sent what the app read for the first request, which can be older
    than itself by as long as the first has been in flight: someone who
    saves and at once reads can be answered by a read that began before
    the save. A request that says `Cache-Control: no-cache` or `no-store`
    always reaches the app, which is how a client asks to read its own
    write. Where every read must see every write before it, keep the
    route out of this.

    **Only a response the response cache would keep is shared**: one that
    succeeded, sets no cookie, and does not say `no-store` or `no-cache`,
    nor `private` unless the request carried one of the `credentials`. It
    has to say how long it is, in `Content-Length`, and be no longer than
    `max_body`: one that does not say is taken for a stream. If it names
    request headers in a `Vary` of its own, a copy goes only to a request
    that carries the same values in them.

    **Whoever waits for a response that is not shared has waited for
    nothing**, for as long as the first took to start answering, and
    then asks the app itself. So does everyone when the first request
    fails, or is cancelled, before its response is whole. Where no
    response is ever shared, a route that always says `no-store` or sets
    a cookie, the wait is all this adds: keep such routes out.

    The first request's response starts when the app starts it, whoever
    is waiting. With nobody waiting at that moment, the rest goes out as
    it comes, untouched. With someone waiting, the body is kept back
    until it is whole, so that the app is never held up by how fast one
    caller reads while others wait on the app. If they have all gone by
    the time the app sends its next piece, what was kept back goes out
    with it, and the rest as it comes.

    **Where it goes among your middleware.** What is outside this sees
    every request. What is inside sees one of those that asked together.

    - Whatever makes a response one caller's own on its way out goes
      inside, where this sees what it did: sessions, and anything else
      that sets a cookie.
    - A limit that is to count every request goes outside.
    - A concurrency limit goes inside: outside, whoever is only waiting
      holds a place.
    - A load shedder goes outermost, as it does anywhere. Whoever is
      waiting here is then counted as in flight.
    - A deadline goes outside, so that the wait counts against it.

    To do this for some routes and not others, give those routes an app
    of their own and mount it, or give a Starlette `Route` or `Mount`
    this as its `middleware`.

    Only GET is answered this way. A GET that says it has a body, with
    `Content-Length` or `Transfer-Encoding`, always reaches the app. One
    whose body is not announced, as HTTP/2 allows, is not told from one
    without.

    Args:
        app: The app to wrap.
        vary: Request headers the responses depend on.
        credentials: The request headers that say who a request is from,
            all of them: the list takes the place of the default.
        max_body: The longest body, in bytes, that is copied and shared.

    Raises:
        TypeError: If an option is of the wrong kind.
        ValueError: If `max_body` is less than 1, or a header's name is
            not one a header can have.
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
        # `Origin` always: an app that answers by it need not say so on a response to a
        # request that sent none, and a browser must not be handed that response.
        self._told_by = (*_header_names("vary", vary), *self._credentials, "origin", *_TERMS)
        self._most = _whole_bytes(max_body)
        self._asking: dict[tuple[object, ...], Asking] = {}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Answer a request with a copy of the response to another, or pass it on to the app."""
        if scope["type"] != "http" or scope["method"] != "GET":
            await self._app(scope, receive, send)
            return
        # A list of its own: what the app does to the request's headers afterwards does
        # not change what was asked.
        headers = Headers(raw=list(scope["headers"]))
        what = self._asked_for(scope, headers)
        if what is None or what in _ANSWERING.get():
            # Its own to be answered. And an endpoint that asks its own app for the very
            # request it is answering would wait for itself.
            await self._app(scope, receive, send)
            return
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
        if shared is None or not shared.is_for(headers):
            await self._app(scope, receive, send)
            return
        await shared.to(send)

    def _asked_for(self, scope: Scope, headers: Headers) -> tuple[object, ...] | None:
        """What tells a request from every other, or `None` for one that is the app's alone."""
        if headers.get("content-length", "0") != "0" or "transfer-encoding" in headers:
            return None  # a GET with a body: what it asks for is not all in its headers
        wants = directives(headers.getlist("cache-control"))
        if "no-cache" in wants or "no-store" in wants:
            # It asks for an answer made for it. Not `max-age=0`, which a browser sends
            # with every reload: a page that many reload at once is the case this is for.
            return None
        return (
            # What one event loop is waiting on cannot be waited on from another, as a
            # second thread's test client has: each loop's requests are among themselves.
            asyncio.get_running_loop(),
            scope.get("scheme", "http"),
            headers.get("host", "").lower(),
            scope.get("root_path", ""),
            scope["path"],
            # As it was sent, where the server says: an app can tell `a%2Fb` from `a/b`.
            scope.get("raw_path"),
            scope.get("query_string", b""),
            *(tuple(headers.getlist(name)) for name in self._told_by),
        )

    async def _first(
        self, what: tuple[object, ...], headers: Headers, scope: Scope, receive: Receive, send: Send
    ) -> None:
        """Pass a request on to the app, and copy its response for whoever asks meanwhile."""
        asking = Asking(asyncio.get_running_loop().create_future())
        self._asking[what] = asking

        def decide(shared: Shared | None) -> None:
            if not asking.decided.done():
                # From here on a request for the same thing begins again: it is no
                # longer in flight, whatever is still being sent of it.
                del self._asking[what]
                asking.decided.set_result(shared)

        # An empty credential names nobody.
        for_one = any(headers.get(name) for name in self._credentials)
        passing = Passing(send, asking, decide, headers, for_one=for_one, most=self._most)
        mark = _ANSWERING.set(_ANSWERING.get() | {what})
        try:
            await self._app(scope, receive, passing.send)
            # An app that is done without having finished its response has nothing whole
            # to share. The others are let go first, to ask for themselves, and do not
            # wait on how fast this caller takes what was kept back for it.
            decide(None)
            await passing.over()
        finally:
            decide(None)  # it failed, or was stopped: the others ask for themselves
            # Collected unfinished, this runs wherever the collector does, and there
            # is nothing of this request's to put back there.
            with contextlib.suppress(ValueError):
                _ANSWERING.reset(mark)


def _header_names(what: str, given: object) -> tuple[str, ...]:
    described = f"{what} must be a list of header names; got {given!r}."
    if isinstance(given, str) or not isinstance(given, Sequence):
        raise TypeError(described)
    names = cast("Sequence[object]", given)
    if not all(isinstance(name, str) for name in names):
        raise TypeError(described)
    texts = cast("Sequence[str]", names)
    if not all(_A_NAME.fullmatch(name) for name in texts):
        # Two names in one piece of text, or a name with a space or a colon, would
        # match no header, and callers it was to tell apart would be taken for one.
        raise ValueError(described)
    return tuple(texts)


def _whole_bytes(given: object) -> int:
    if isinstance(given, bool) or not isinstance(given, int):
        msg = f"max_body must be a whole number of bytes; got {given!r}."
        raise TypeError(msg)
    if given < 1:
        msg = f"max_body must be at least 1; got {given!r}."
        raise ValueError(msg)
    return given
