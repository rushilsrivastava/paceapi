"""Coalesce identical concurrent requests into one app call: `CoalescingMiddleware`."""

import asyncio
import contextlib
from collections.abc import Sequence
from contextvars import ContextVar
from typing import Final, final

from starlette.datastructures import Headers
from starlette.requests import HTTPConnection
from starlette.types import ASGIApp, Receive, Scope, Send

from paceapi._headers import names_of_headers
from paceapi.cache._http import directives
from paceapi.integrations._callers import scheme_headers, user_apart
from paceapi.integrations._copies import Asking, Passing, Shared
from paceapi.integrations._response_options import whole_bytes

_ANSWERING: Final[ContextVar[frozenset[tuple[object, ...]]]] = ContextVar(
    "paceapi_coalescing", default=frozenset()
)
"""What the code that is running now is the first request for."""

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


type _Whose = tuple[object, tuple[str, ...]]
"""Who is signed in to a request and what it may do, as far as the app's authentication says."""


def _its_own(headers: Headers) -> bool:
    """Whether a request is to be answered by the app, whatever else is asked meanwhile."""
    if headers.get("content-length", "0") != "0" or "transfer-encoding" in headers:
        return True  # a GET with a body: what it asks for is not all in its headers
    wants = directives(headers.getlist("cache-control"))
    # It asks for an answer made for it. Not `max-age=0`, which a browser sends with
    # every reload: a page that many reload at once is the case this is for.
    return "no-cache" in wants or "no-store" in wants


@final
class CoalescingMiddleware:
    """Serve identical concurrent requests with one call to the app.

    ```python
    app.add_middleware(CoalescingMiddleware)
    ```

    While a `GET` is in flight, another `GET` for the same resource waits
    for it and receives a copy of the same response: its status, headers
    and body. The first request is the leader, and the requests waiting on
    it are waiters. A hundred concurrent requests for one slow page cost
    the app one call. Nothing is cached: once the response has been sent,
    the next request reaches the app again.

    Two requests match when they have the same scheme, host, path and
    query string, the same `Origin`, and the same values in the headers
    listed in `credentials` and `vary`. Their conditional and range
    headers must match as well: a request that sends `If-None-Match` or
    a similar conditional header, or asks for a part with `Range`, does
    not coalesce with one that does not.

    - **Callers are identified by the headers in `credentials`:**
      Callers your app distinguishes by those headers never receive one
      another's responses. If it distinguishes them by anything else,
      such as an `X-API-Key` header or the `X-Forwarded-For` a proxy
      sets, pass the complete list in `credentials`, that header and the
      two defaults: the list replaces the default. A caller identified
      by something outside the headers, such as a client certificate or
      the peer address of the connection, is not distinguished here: do
      not coalesce such routes.
    - **FastAPI security schemes:** A header that a security scheme of
      the matched route reads, such as the one `APIKeyHeader` names,
      identifies a caller whether or not `credentials` lists it. A
      response is sent only to waiting requests that carry the same
      value of it. Requests with different values still wait for the
      first response, until `credentials` lists the header. A header
      that a dependency of your own reads is not detected. Nor is a
      scheme behind a middleware between this one and the route that
      copies the scope, or one on a frontend that `app.frontend()`
      serves directly on the app.
    - **A signed-in user receives only that user's responses:** This
      applies to the user and the scopes Starlette's
      `AuthenticationMiddleware` sets. Where it runs outside this
      middleware, two requests match only when it gave both the same
      user and the same scopes. A request from a user whose `identity`
      is not a string, an integer or a UUID, or whose scopes are not
      strings, always reaches the app. The `identity` must be unique
      across the whole app: if IDs repeat between tenants, include the
      tenant in it. Where it runs inside this
      middleware, requests are matched on their headers alone, and a
      response made for a signed-in user is not shared. A request that
      would have been signed in can still receive a response made for
      nobody, and a middleware between the two that copies the scope
      hides the user: put authentication outside.
    - **Waiters do not run the app:** A waiting request does not reach
      the route's dependencies or a limit on the route, which counts
      only the one request that reached it. Per-request response headers,
      such as a request ID, are the leader's on every copy. Rate limit
      headers are the exception: they are stripped from the copies,
      because the waiters were not counted.
    - **A waiter can receive data read before a write:** It receives what
      the app read for the leader, which can be stale by as long as the
      leader has been in flight: a client that writes and immediately
      reads can be served by a read that began before the write. A
      request with `Cache-Control: no-cache` or `no-store` always reaches
      the app, which is how a client asks to read its own write. Do not
      coalesce a route where every read must observe every earlier write.
    - **Only a response the response cache would store is shared:** It
      must be successful, set no cookie, and carry neither `no-store` nor
      `no-cache`, nor `private` unless the request carried one of the
      `credentials` or is from a signed-in user. It must be for the user
      the request was matched as: one from an endpoint that signs the
      request in or out is not shared. It must declare its length in
      `Content-Length` and be no longer than `max_body`: a response
      without `Content-Length` is treated as a stream. If its own `Vary`
      lists request headers, a copy goes only to a request with the same
      values in those headers.
    - **Waiting on an unshared response is wasted latency:** The waiter
      waits until the leader starts its response, then calls the app
      itself. So does every waiter when the leader fails, or is
      cancelled, before its response is complete. On a route whose
      responses are never shared, such as one that always sends
      `no-store` or sets a cookie, the wait is the only effect: do not
      coalesce such routes.

    The leader's response starts when the app starts it, whether or not
    anyone is waiting. With no waiters at that moment, the rest is passed
    through unchanged as it arrives. With waiters, the body is buffered
    until it is complete, so that the app is never blocked by how fast
    one caller reads while others wait on the app. If every waiter has
    left by the time the app sends its next chunk, the buffered body is
    sent with it, and the rest is passed through as it arrives.

    **Middleware order:** Middleware outside this one sees every request.
    Middleware inside sees one request of each coalesced group.

    - Starlette's `AuthenticationMiddleware` goes outside, so that the
      user is known when a request is matched.
    - Anything that makes a response specific to one caller on its way
      out goes inside, where this middleware sees the result: sessions,
      and anything else that sets a cookie.
    - A session that authentication reads is the exception. It goes
      outside both: `SessionMiddleware`, then `AuthenticationMiddleware`,
      then this. Each request's session cookie is then written from its
      own session. A request that is sent a copy does not run the
      endpoint, so a `GET` route that writes to the session is not one
      to coalesce.
    - A limit that must count every request goes outside.
    - A concurrency limit goes inside: outside, a request that is only
      waiting holds a slot.
    - A load shedder goes outermost, as it does anywhere. Requests
      waiting here then count as in flight.
    - A deadline goes outside, so that the wait counts toward it.

    To coalesce some routes and not others, mount those routes as an app
    of their own, or pass this as the `middleware` of a Starlette `Route`
    or `Mount`.

    Only `GET` requests are coalesced. A `GET` that announces a body,
    with `Content-Length` or `Transfer-Encoding`, always reaches the app.
    A `GET` whose body is not announced, which HTTP/2 allows, is not
    distinguished from one without a body.

    Args:
        app: The app to wrap.
        vary: Request headers the responses depend on.
        credentials: The request headers that carry a caller's
            credentials. Pass all of them: the list replaces the default.
        max_body: The largest body, in bytes, that is buffered and shared.

    Raises:
        TypeError: If an option has the wrong type.
        ValueError: If `max_body` is less than 1, or a header name is not
            a valid one.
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
        self._credentials = names_of_headers("credentials", credentials)
        self._known = frozenset(name.lower() for name in self._credentials)
        # `Origin` always: an app that answers by it need not say so on a response to a
        # request that sent none, and a browser must not be handed that response.
        self._told_by: tuple[str, ...] = (
            *names_of_headers("vary", vary),
            *self._credentials,
            "origin",
            *_TERMS,
        )
        self._most = whole_bytes(max_body)
        self._asking: dict[tuple[object, ...], Asking] = {}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Send a request a copy of another request's response, or forward it to the app."""
        if scope["type"] != "http" or scope["method"] != "GET":
            await self._app(scope, receive, send)
            return
        # A list of its own: what the app does to the request's headers afterwards does
        # not change what was asked.
        headers = Headers(raw=list(scope["headers"]))
        # Read once: what an app's user says of itself may not be there to be read again.
        try:
            whose = None if _its_own(headers) else user_apart(HTTPConnection(scope))
        except Exception:  # noqa: BLE001 - a user's class is the app's, and can fail
            whose = None
        if whose is None:
            # Whom it is from, or what it may do, nothing here can tell: what is made
            # for it could be handed to another, so it is this request's alone.
            await self._app(scope, receive, send)
            return
        what = self._asked_for(scope, headers, whose)
        if what in _ANSWERING.get():
            # An endpoint that asks its own app for the very request it is answering
            # would wait for itself.
            await self._app(scope, receive, send)
            return
        asking = self._asking.get(what)
        if asking is None:
            await self._first(what, scope, receive, send, whose=whose, headers=headers)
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

    def _asked_for(self, scope: Scope, headers: Headers, whose: _Whose) -> tuple[object, ...]:
        """What tells a request from every other."""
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
            # The user and the scopes the app's authentication has for it, where that
            # ran before this.
            whose,
            *(tuple(headers.getlist(name)) for name in self._told_by),
        )

    async def _first(  # noqa: PLR0913 - a request, and what it was matched by
        self,
        what: tuple[object, ...],
        scope: Scope,
        receive: Receive,
        send: Send,
        *,
        whose: _Whose,
        headers: Headers,
    ) -> None:
        """Pass a request on to the app, and copy its response for whoever asks meanwhile."""
        asking = Asking(asyncio.get_running_loop().create_future())

        def decide(shared: Shared | None) -> None:
            if not asking.decided.done():
                # From here on a request for the same thing begins again: it is no
                # longer in flight, whatever is still being sent of it.
                del self._asking[what]
                asking.decided.set_result(shared)

        def also_by() -> tuple[str, ...] | None:
            # Asked when the response starts. Authentication that runs after this
            # middleware has signed the request in by then, or said what it may do,
            # and an endpoint may have signed it in or out: what was made for that
            # user is not for whoever matched the request as it came.
            connection = HTTPConnection(scope)
            try:
                same = user_apart(connection) == whose
            except Exception:  # noqa: BLE001 - a user's class is the app's, and can fail
                # Who it is from now cannot be told. The response is not shared, and
                # still goes to the caller it was made for.
                same = False
            if not same:
                return None
            # The request has matched a route by now. A header that one of the route's
            # security schemes reads says who a request is from, told of it or not.
            return tuple(name for name in scheme_headers(connection) if name not in self._known)

        # An empty credential names nobody. A signed-in user is one caller without
        # one. What a request may do is not who it is from: two keys may do the same.
        for_one = whose[0] is not None or any(headers.get(name) for name in self._credentials)
        passing = Passing(
            send, asking, decide, headers, for_one=for_one, most=self._most, also_by=also_by
        )
        # Waited on from here, and from here whatever happens lets the waiting go.
        self._asking[what] = asking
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
