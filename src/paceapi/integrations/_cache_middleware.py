"""Keeping responses in front of an app: `ResponseCacheMiddleware`."""

from collections.abc import Sequence
from typing import cast, final

from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from paceapi.cache._http import Come, cache_status
from paceapi.cache.namespace import Namespace
from paceapi.integrations._response_options import SAFE, SAYS_WHO
from paceapi.keys import Key, resolve


@final
class ResponseCacheMiddleware:
    """Keep the responses of routes anyone may read, and send them without reaching the app.

    ```python
    pages = cache.namespace("pages", ttl=60)
    app.add_middleware(ResponseCacheMiddleware, namespace=pages, resource="public")
    ```

    It answers before the app is reached, and so before anything in the
    app has asked who the request is from. So it is for what is the same
    for everyone: a request that carries `Authorization` or a cookie is
    passed on, and nothing is read or kept for it. For a route that is
    someone's own, use
    [`Namespace.response`][paceapi.cache.namespace.Namespace.response] on
    the endpoint, which runs after the route's dependencies. Or give
    `scope` a key, and each caller it names has responses of their own.

    Only GET and HEAD are kept. A response is told by its path and query,
    and by the request headers named in `vary`. It is kept and sent again
    as [`Namespace.response`][paceapi.cache.namespace.Namespace.response]
    keeps one that an endpoint built: its status, headers and bytes, with
    an `ETag`, a 304 for a client that has it, `Cache-Status`, and a
    request's `no-cache` and `no-store` honoured. A response that did not
    succeed, sets a cookie or says `no-store` is not kept, and neither is
    one whose own `Vary` names a header that `vary` does not.

    The app's response is held until it is whole, so that it can be kept.
    One longer than `max_body` is let through as it comes, and not kept.

    Args:
        app: The app to wrap.
        namespace: Where the responses are kept.
        resource: What they are filed under, for
            [`invalidate`][paceapi.cache.namespace.Namespace.invalidate].
        ttl: How many seconds to keep a response, if not the namespace's
            own.
        scope: Who a request is from: a key, as a limit's, called with the
            request. Each caller it names has responses of their own, and
            a request it names nobody for is passed on.
        client_ttl: How many seconds whoever receives a response may keep
            it, sent as `Cache-Control: max-age`.
        private: Whether to send `Cache-Control: private`.
        vary: Request headers the responses depend on.
        max_body: The longest body, in bytes, that is held and kept.

    Raises:
        TypeError: If an option is of the wrong kind, or no time to live
            is known.
        ValueError: If a time or `max_body` is out of range.
    """

    def __init__(  # noqa: PLR0913 - each option is independent and keyword-only
        self,
        app: ASGIApp,
        *,
        namespace: Namespace,
        resource: str,
        ttl: float | None = None,
        scope: Key | None = None,
        client_ttl: float | None = None,
        private: bool = False,
        vary: Sequence[str] = (),
        max_body: int = 1_048_576,
    ) -> None:
        self._app = app
        self._key = _a_key(scope)
        self._most = _whole_bytes(max_body)
        kept = _a_namespace(namespace).response(
            resource,
            scope=None if scope is None else "whose",
            ttl=ttl,
            client_ttl=client_ttl,
            private=private,
            vary=vary,
        )
        self._answer = kept(self._from_the_app)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Answer a request with what is kept, or pass it on to the app."""
        if scope["type"] != "http" or scope["method"] not in SAFE:
            await self._app(scope, receive, send)
            return
        request = Request(scope, receive)
        whose: str | None = None
        if self._key is not None:
            whose = await resolve(self._key, request)
        elif any(name in request.headers for name in SAYS_WHO):
            # Made for whoever it names, perhaps. Kept, it would be sent to everyone.
            await self._app(scope, receive, _Marked(send, "bypass").send)
            return
        response = await self._answer(request, whose, send)
        await response(scope, receive, send)

    async def _from_the_app(
        self,
        request: Request,
        whose: str | None,  # noqa: ARG002 - read by the decorator: whose response it is
        send: Send,
    ) -> Response:
        """Get the app's response to a request: whole, or already sent."""
        held = _Held(send, self._most)
        await self._app(request.scope, request.receive, held.send)
        return await held.response()


@final
class _Marked:
    """What sends an app's response on, saying in `Cache-Status` how it was come by."""

    def __init__(self, send: Send, come: Come) -> None:
        self._send = send
        self._come: Come = come

    async def send(self, message: Message) -> None:
        if message["type"] == "http.response.start":
            message = _saying(message, self._come)
        await self._send(message)


@final
class _Held:
    """An app's response, held until it is whole, or let through once it cannot be kept."""

    def __init__(self, send: Send, most: int) -> None:
        self._send = send
        self._most = most
        self._start: Message | None = None
        self._body = bytearray()
        self._whole = False
        self._through = False

    async def send(self, message: Message) -> None:
        """Take one message of the response from the app."""
        if self._through:
            await self._send(message)
        elif message["type"] == "http.response.start" and self._start is None:
            self._start = message
        elif self._whole:
            pass  # whatever an app sends after the end of its response is no part of it
        elif message["type"] == "http.response.body" and self._start is not None:
            self._body += message.get("body", b"")
            self._whole = not message.get("more_body", False)
            if len(self._body) > self._most:
                await self._let_go()
        else:
            # Something else: trailers, a file for the server to send. Nothing to keep.
            await self._let_go()
            await self._send(message)

    async def response(self) -> Response:
        """The response, now that the app is done: whole, or one that has been sent already."""
        if self._start is None or not self._whole or self._through:
            await self._let_go()
            return _Sent()
        response = Response(bytes(self._body), self._start["status"])
        length = [pair for pair in response.raw_headers if pair[0] == b"content-length"]
        theirs = list(self._start.get("headers", []))
        if any(name.lower() == b"content-length" for name, _ in theirs):
            length = []  # the app said how long it is
        # A response that came in pieces is whole now, and is sent as one of a known length.
        response.raw_headers = [*theirs, *length]
        return response

    async def _let_go(self) -> None:
        """Send on what has been held, and from now on whatever comes."""
        if self._through:
            return
        self._through = True
        if self._start is not None:
            await self._send(_saying(self._start, "miss"))
            if self._body or self._whole:
                more = not self._whole
                await self._send(
                    {"type": "http.response.body", "body": bytes(self._body), "more_body": more}
                )
            self._body.clear()


@final
class _Sent(Response):
    """A response that has been sent already: there is nothing left to send, or to keep."""

    def __init__(self) -> None:
        self.status_code = 200
        self.background = None
        self.raw_headers = []

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Send nothing more."""


def _saying(start: Message, come: Come) -> Message:
    """The message that starts a response, with how this cache came by it added to it."""
    headers = list(start.get("headers", []))
    theirs = [value.decode("latin-1") for name, value in headers if name.lower() == b"cache-status"]
    headers = [pair for pair in headers if pair[0].lower() != b"cache-status"]
    said = cache_status(come, before=", ".join(theirs) or None)
    headers.append((b"cache-status", said.encode("latin-1")))
    return {**start, "headers": headers}


def _a_namespace(given: object) -> Namespace:
    if not isinstance(given, Namespace):
        msg = (
            "namespace must be a namespace of a cache, as cache.namespace(...) gives; "
            f"got {given!r}."
        )
        raise TypeError(msg)
    return given


def _a_key(given: object) -> Key | None:
    if given is not None and not callable(given):
        msg = f"scope must be a key, something to call with the request; got {given!r}."
        raise TypeError(msg)
    return cast("Key | None", given)


def _whole_bytes(given: object) -> int:
    if isinstance(given, bool) or not isinstance(given, int) or given < 1:
        msg = f"max_body must be a whole number of bytes, at least 1; got {given!r}."
        raise ValueError(msg)
    return given
