"""Keeping responses in front of an app: `ResponseCacheMiddleware`."""

from collections.abc import Callable, Sequence
from typing import cast, final

from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from paceapi._headers import names_of_headers
from paceapi.cache._http import Come, cache_status, vary
from paceapi.cache.namespace import Namespace
from paceapi.integrations._held import Held, saying
from paceapi.integrations._kept_responses import all_of, may_be_kept
from paceapi.integrations._response_options import whole_bytes
from paceapi.integrations._responses import route_of
from paceapi.keys import Key, address_alone, resolve, takes_connection

_EVENTS = "text/event-stream"
"""The content type of a response that is sent a piece at a time for as long as it lasts."""


@final
class ResponseCacheMiddleware:
    """Keep the responses of routes anyone may read, and send them without reaching the app.

    ```python
    pages = cache.namespace("pages", ttl=60)
    app.add_middleware(ResponseCacheMiddleware, namespace=pages, resource="public")
    ```

    It answers before the app is reached, and so before anything in the
    app has asked who the request is from. So it is for what is the same
    for everyone. A request that carries `Authorization` or a cookie is
    passed on, and nothing is read or kept for it. Nothing in the app
    sees a request that is answered from here, a limit on its route
    included: a limit that is to count every request goes outside this.

    **It knows a caller only by those two headers.** If your app tells
    callers apart by anything else, an `X-API-Key` header for one, give
    `credentials` the whole list, that header and the two: what you give
    takes the place of the default. Otherwise what is kept for one caller
    is sent to the next.
    A caller told apart by address, or by a client certificate, cannot be
    seen from here at all: keep such routes on the endpoint instead, with
    [`Namespace.response`][paceapi.cache.namespace.Namespace.response],
    which runs after the route's dependencies.

    A route behind this that keeps its own responses with
    `Namespace.response` sends `Vary` with the cache's credential headers
    unless it is `shared=True`. What depends on a header that `vary` here
    does not name is not kept here, so name them, or keep such a route in
    one place.

    With `entity`, each caller it names has responses of their own, sent
    with `Cache-Control: private`. The key decides alone then: the
    headers above are no longer looked at, so it must name the user, as a
    token or an API key does, and never an address many users share.

    **The key is taken at its word, and the app is not asked again.**
    Whoever sends what the key reads is sent what is kept under it. So
    read something only that caller can send, a token or a session
    cookie, and never a name anyone can claim, such as a user id in a
    header. A key of your own gives a digest of a secret, as
    `RequestHeader` does, and never the secret: what a key gives is
    written into the names of keys in the store.

    A kept response is sent without your app's own checks. A token that
    has been revoked since is still answered until what is kept for it
    runs out. Keep `ttl` short, or keep such routes on the endpoint,
    where a response is looked for after the route's dependencies have
    run.

    Each caller's responses are filed under that caller, so
    `namespace.invalidate(resource)` does not reach them. Invalidate one
    caller's with `namespace.entity(whose).invalidate(resource)`, where
    `whose` is what the key gives for them, and everyone's with
    `namespace.invalidate()`.

    Only GET is kept. A response is told by the scheme, host and path that
    were asked for, the query, and the request headers named in `vary`. It
    is kept and sent again as
    [`Namespace.response`][paceapi.cache.namespace.Namespace.response]
    keeps one that an endpoint built: its status, headers and bytes, with
    an `ETag`, a 304 for a client that has it, `Cache-Status`, and a
    request's `no-cache` and `no-store` honoured. A response that did not
    succeed, sets a cookie or says `no-store` is not kept, and neither is
    one whose own `Vary` names a header that `vary` does not.

    That last rule decides where this goes among your middleware. One
    that adds `Vary` to every response, as Starlette's `CORSMiddleware`
    does with `Origin` and `GZipMiddleware` with `Accept-Encoding`, must
    either be outside this one, or have its header named in `vary`:
    otherwise nothing is ever kept.

    A response that may be kept is held until its last byte, and then
    kept and sent on at once: what the app does afterwards, a background
    task for one, is not waited for, and is not done again when the
    response is sent from here. A response that will not be kept is not
    held at all: one that says so in its status or headers, an event
    stream, and one that says it is longer than `max_body`. One that
    turns out longer is let go as soon as it is.

    Args:
        app: The app to wrap.
        namespace: Where the responses are kept.
        resource: What they are filed under, for
            [`invalidate`][paceapi.cache.namespace.Namespace.invalidate].
            With `entity`, under each caller: see above.
        ttl: How many seconds to keep a response, if not the namespace's
            own.
        entity: Who a request is from: a key, as a limit's, called with the
            request alone. Each caller it names has responses of their
            own, and a request it names nobody for is passed on.
        client_ttl: How many seconds whoever receives a response may keep
            it, sent as `Cache-Control: max-age`.
        vary: Request headers the responses depend on.
        credentials: The request headers that say who a request is from,
            all of them: the list takes the place of the cache's own,
            which is what is used when none is given.
            Without `entity`, a request that carries one is passed on. With
            or without, they are sent as `Vary` on every response, so that
            a browser or a cache further on does not hand one caller what
            it kept for another.
        max_body: The longest body, in bytes, that is held and kept.

    Raises:
        TypeError: If an option is of the wrong kind, no time to live is
            known, or `entity` is a key that needs more than the request,
            or an address.
        ValueError: If a time is out of range, `max_body` is less than 1,
            or `vary` or `credentials` holds what could never be a
            header's name.
    """

    def __init__(  # noqa: PLR0913 - each option is independent and keyword-only
        self,
        app: ASGIApp,
        *,
        namespace: Namespace,
        resource: str,
        ttl: float | None = None,
        entity: Key | None = None,
        client_ttl: float | None = None,
        vary: Sequence[str] = (),
        credentials: Sequence[str] | None = None,
        max_body: int = 1_048_576,
    ) -> None:
        self._app = app
        self._key = _a_key(entity)
        self._most = whole_bytes(max_body)
        named = None if credentials is None else names_of_headers("credentials", credentials)
        # Checked here and by itself: text is a sequence of letters, each a name.
        varying = names_of_headers("vary", vary)
        kept = _a_namespace(namespace).response(
            resource,
            entity=None if entity is None else "whose",
            key=_asked_for,
            ttl=ttl,
            client_ttl=client_ttl,
            shared=True,
            vary=varying,
            methods=("GET",),
        )
        self._route = route_of(kept(_asked))
        self._credentials = self._route.credentials if named is None else named
        # What tells kept responses apart: with a key, the key and not those headers.
        self._varying = (*varying, *(() if entity is not None else self._credentials))
        # Whatever keeps a response further on, a browser two callers share for one, is
        # told by `Vary` which headers a response was answered by: on every response.
        self._told = (*varying, *self._credentials)
        # Which requests are answered from what is kept is decided here, before the route.
        self._route.answers_for(self._varying, private=entity is not None)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Answer a request with what is kept, or pass it on to the app."""
        if scope["type"] != "http" or scope["method"] != "GET":
            await self._app(scope, receive, send)
            return
        request = Request(scope, receive)
        whose: str | None = None
        if self._key is not None:
            named = await resolve(self._key, request)
            whose = named if named and named.strip() else None
        elif any(name in request.headers for name in self._credentials):
            # Made for whoever it names, perhaps. Kept, it would be sent to everyone.
            await self._app(scope, receive, _marking(send, self._passed("bypass")))
            return
        kept, asking = await self._route.look(request, None, {"request": request, "whose": whose})
        if asking is None:
            await self._telling(kept)(scope, receive, send)
            return
        if asking.target is None or asking.seen is None:
            # Nothing is kept for this request, or the store could not be read and nothing
            # can be: there is nothing to hold its response for.
            await self._app(scope, receive, _marking(send, self._passed(asking.come)))
            return

        async def whole(response: Response) -> None:
            answer = await self._route.keep(asking, response, request, None, ())
            await self._telling(answer)(scope, receive, send)

        passed = self._passed(asking.come)
        held = Held(send, self._most, passed, self._worth_holding(whose), whole)
        await self._app(scope, receive, held.send)
        await held.over()

    def _passed(self, come: Come) -> Callable[[Message], Message]:
        """Make what marks the start of a response that is passed on and not kept.

        It says how the response was come by. With an `entity` it also says the
        response is for one caller, as a kept one does: it was made for
        whoever the key names, whether or not it could be kept.
        """

        def marked(start: Message) -> Message:
            status, private = cache_status(come), self._key is not None
            return saying(start, status, private=private, varying=self._told)

        return marked

    def _telling(self, answer: object) -> Response:
        """A response that answers from here, saying which headers tell callers apart."""
        response = cast("Response", answer)
        told = vary(response.headers.get("vary"), self._told)
        if told is not None:
            response.headers["vary"] = told
        return response

    def _worth_holding(
        self, whose: str | None
    ) -> Callable[[Message, Sequence[tuple[str, str]]], bool]:
        """Make what says, from how a response starts, whether it could be kept at all."""

        def could_be_kept(start: Message, headers: Sequence[tuple[str, str]]) -> bool:
            if start.get("trailers") or not may_be_kept(
                start["status"], headers, for_one=whose is not None, varying=self._varying
            ):
                return False
            if any(
                kind.partition(";")[0].strip().lower() == _EVENTS
                for kind in all_of(headers, "content-type")
            ):
                return False
            lengths = all_of(headers, "content-length")
            return not lengths or (
                lengths[0].isascii() and lengths[0].isdigit() and int(lengths[0]) <= self._most
            )

        return could_be_kept


async def _asked(request: Request, whose: str | None) -> None: ...  # stands for the app


def _asked_for(request: Request) -> list[str]:
    """What a request asks for: how, the host, and the path, wherever the app is mounted."""
    scope = request.scope
    return [
        # An app that sends plain HTTP on to HTTPS does so inside this.
        str(scope.get("scheme", "http")),
        request.headers.get("host", "").lower(),
        str(scope.get("root_path", "")),
        str(scope["path"]),
    ]


def _marking(send: Send, passed: Callable[[Message], Message]) -> Send:
    """Make what sends an app's response on, with its start marked as one passed on."""

    async def marked(message: Message) -> None:
        if message["type"] == "http.response.start":
            message = passed(message)
        await send(message)

    return marked


def _a_namespace(given: object) -> Namespace:
    if not isinstance(given, Namespace):
        msg = (
            "namespace must be a namespace of a cache, as cache.namespace(...) gives; "
            f"got {given!r}."
        )
        raise TypeError(msg)
    return given


def _a_key(given: object) -> Key | None:
    if given is None:
        return None
    if not callable(given):
        msg = f"entity must be a key, something to call with the request; got {given!r}."
        raise TypeError(msg)
    key = cast("Key", given)
    if address_alone(key):
        msg = (
            "entity must say whose a response is, and an address does not say whose a response "
            "is: everyone behind it would be sent the first one's. Use a key that names the "
            "user, such as RequestHeader('X-API-Key'), and does not fall back to an address "
            "for whoever it names nobody for, as first_of(..., client_ip) does."
        )
        raise TypeError(msg)
    if not takes_connection(key):
        name = getattr(key, "__name__", repr(key))
        msg = (
            f"The key {name} needs more than the connection, and here a key is called with "
            "the request alone. A key that takes other parameters is resolved by FastAPI: "
            "keep such a route on its endpoint, with Namespace.response and entity=."
        )
        raise TypeError(msg)
    return key
