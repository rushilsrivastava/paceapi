"""An app-wide response cache: `ResponseCacheMiddleware`."""

import json
import logging
from collections.abc import Callable, Sequence
from typing import cast, final

from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from paceapi._headers import names_of_headers
from paceapi._logs import say
from paceapi.cache._http import Come, cache_status, vary
from paceapi.cache.namespace import Namespace
from paceapi.integrations._callers import scheme_headers, signed_in_user
from paceapi.integrations._held import Held, saying
from paceapi.integrations._kept_responses import HELD, all_of, refused
from paceapi.integrations._response_options import a_resource, whole_bytes
from paceapi.integrations._responses import route_of
from paceapi.integrations._routes import route_scope
from paceapi.keys import Key, address_alone, not_read, resolve, takes_connection

_EVENTS = "text/event-stream"
"""The content type of a response that is sent a piece at a time for as long as it lasts."""


@final
class ResponseCacheMiddleware:
    """Cache the responses of public routes and serve them before the app runs.

    ```python
    pages = cache.namespace("pages", ttl=60)
    app.add_middleware(ResponseCacheMiddleware, namespace=pages, resource="public")
    ```

    The middleware answers before the app runs, and so before anything in
    the app has identified the caller. Use it for responses that are the
    same for every caller. A request that carries a credential header,
    `Authorization` or `Cookie` by default, is passed through to the app,
    and nothing is read or stored for it. So is a request that Starlette's
    `AuthenticationMiddleware` has authenticated, when that middleware
    runs before this one. When it runs after this one, the response to a
    request it authenticated is not stored, but that request can still be
    served a response cached for anonymous requests: put
    `AuthenticationMiddleware` outside this middleware. A request served
    from the cache reaches nothing in the app, including a limit on its
    route: a limit that must count every request goes outside this
    middleware.

    - **Callers are identified only by the credential headers:** If your
      app identifies callers by anything else, such as an `X-API-Key`
      header, pass the complete list in `credentials`, that header and
      the two defaults: the list replaces the default. Otherwise a
      response cached for one caller is sent to the next. A caller
      identified by address, or by a client certificate, cannot be
      distinguished here at all: cache such routes on the endpoint
      instead, with
      [`Namespace.response`][paceapi.cache.namespace.Namespace.response],
      which runs after the route's dependencies.
    - **FastAPI security schemes:** A header that a security scheme of
      a route reads, such as the one `APIKeyHeader` names, identifies a
      caller whether or not `credentials` lists it. Without `entity`,
      nothing is stored for a route whose scheme reads a header that is
      not listed, and one warning names the route and the header. A
      header that a dependency of your own reads is not detected. Nor is
      a scheme behind a middleware between this one and the route that
      copies the scope, or one on a frontend that `app.frontend()`
      serves directly on the app.
    - **Routes that cache their own responses:** A route behind this
      middleware that caches its own responses with `Namespace.response`
      sends `Vary` with the cache's credential headers unless it is
      `shared=True`. With `entity`, or with `credentials` that differ
      from the cache's, those headers are not among the ones this
      middleware tells responses apart by, and such a response is not
      cached here: list them in `vary`, or cache such a route in one
      place only. A response this middleware buffers gets its `max-age`
      here and not from its route, unless the route sets `client_ttl`.
    - **Per-caller caching with `entity`:** Each caller the key
      identifies has their own cached copies, sent with
      `Cache-Control: private`. The key alone then identifies the caller:
      the credential headers are no longer checked, so the key must
      identify the user, as a token or an API key does, and never an
      address that many users share.
    - **The key is trusted, and the app is not consulted:** Any request
      that sends what the key reads is served what is cached under it.
      The key must therefore read something only that caller can send,
      such as a token or a session cookie, and never an identifier
      anyone can claim, such as a user ID in a header. A custom key must
      return a digest of a secret, as `RequestHeader` does, and never the
      secret itself: a key's value is written into the names of keys in
      the store.
    - **Revoked credentials:** A cached response is sent without your
      app's own checks. A token revoked in the meantime is still served
      until what is cached for it expires. Keep `ttl` short, or cache
      such routes on the endpoint, where the cache is read after the
      route's dependencies have run.
    - **Invalidation with `entity`:** Each caller's responses are stored
      under that caller, so `namespace.invalidate(resource)` does not
      invalidate them. Invalidate one caller's with
      `namespace.entity(whose).invalidate(resource)`, where `whose` is
      the key's value for that caller, and every caller's with
      `namespace.invalidate()`.

    Only `GET` requests are cached. The cache key is the requested scheme,
    host and path, the query, and the request headers listed in `vary`. A
    response is stored and served as
    [`Namespace.response`][paceapi.cache.namespace.Namespace.response]
    stores one that an endpoint built: its status, headers and body
    bytes, with an `ETag`, a `304` for a client that already has it,
    `Cache-Status`, and a request's `no-cache` and `no-store` honored. A
    response that is not successful, sets a cookie or sends `no-store` is
    not cached, and neither is one whose own `Vary` lists a header that
    `vary` does not.

    **Middleware order:** That last rule determines where this middleware
    goes among the others. Middleware that adds `Vary` to every response,
    as Starlette's `CORSMiddleware` does with `Origin` and
    `GZipMiddleware` with `Accept-Encoding`, must either be outside this
    one or have its header listed in `vary`: otherwise nothing is ever
    cached.

    **Buffering:** A response that may be cached is buffered until its
    last byte, then stored and sent immediately: anything the app does
    afterwards, such as a background task, is not awaited, and does not
    run again when the response is served from the cache. A response that
    will not be cached is not buffered at all: one whose status or
    headers rule it out, an event stream, and one that declares a length
    greater than `max_body`. One that turns out to be longer is passed
    through as soon as it exceeds `max_body`.

    Args:
        app: The app to wrap.
        namespace: The namespace the responses are stored in.
        resource: The resource they are stored under, for
            [`invalidate`][paceapi.cache.namespace.Namespace.invalidate].
            With `entity`, under each caller: see above.
        ttl: The TTL in seconds for a response. Defaults to the
            namespace's.
        entity: The key that identifies a request's caller: a key
            function, as for a rate limit, called with the request only.
            Each caller it identifies has their own cached copies, and a
            request it returns no key for is passed through to the app.
        client_ttl: Seconds the recipient of a response may cache it, sent
            as `Cache-Control: max-age`. Defaults to the namespace's, and
            then to the cache's. With none of the three, a response is
            sent with the seconds it has left in the cache, or with no
            `max-age` when `entity` is set: `Vary` need not list what the
            key reads.
        vary: Request headers the responses depend on.
        credentials: The request headers that carry a caller's
            credentials. Pass all of them: the list replaces the default,
            which is the cache's own `credentials`, or `Authorization`
            and `Cookie` when the cache names none. Without `entity`, a
            request that
            carries one is passed through to the app. With or without
            it, they are sent as `Vary` on every response to a `GET`, so
            that a browser or a downstream cache does not serve one
            caller what it stored for another.
        max_body: The largest body, in bytes, that is buffered and cached.

    Raises:
        TypeError: If an option has the wrong type, no TTL is set
            anywhere, or `entity` is a key that needs more than the
            request, or a key that can identify a caller by address alone.
        ValueError: If a duration is out of range, `max_body` is less than
            1, or `vary` or `credentials` contains a value that is not a
            valid header name.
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
            # Checked here: left out, it would be taken from an endpoint, and the
            # middleware has none of the app's to take it from.
            a_resource(resource),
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
        self._known = frozenset(name.lower() for name in self._credentials)
        self._told_why = False
        # What tells kept responses apart: with a key, the key and not those headers.
        self._varying = (*varying, *(() if entity is not None else self._credentials))
        # Whatever keeps a response further on, a browser two callers share for one, is
        # told by `Vary` which headers a response was answered by: on every response.
        self._told = (*varying, *self._credentials)
        # Which requests are answered from what is kept is decided here, before the route.
        self._route.answers_for(self._varying, private=entity is not None)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Serve a request from the cache, or pass it through to the app."""
        if scope["type"] != "http" or scope["method"] != "GET":
            await self._app(scope, receive, send)
            return
        request = Request(scope, receive)
        whose: str | None = None
        if self._key is not None:
            named = await resolve(self._key, request)
            whose = named if named and named.strip() else None
        elif self._signed(request):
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

        # What is held here is told how long it is good for from here. A route behind
        # this that keeps its own responses leaves that to whatever holds them.
        further_out: object = scope.get(HELD)
        scope[HELD] = True

        async def whole(response: Response) -> None:
            scope[HELD] = further_out
            answer = await self._route.keep(asking, response, request, None, ())
            await self._telling(answer)(scope, receive, send)

        passed = self._passed(asking.come)
        held = Held(send, self._most, passed, self._worth_holding(whose, request), whole)
        await self._app(scope, receive, held.send)
        await held.over()

    def _signed(self, request: Request) -> bool:
        """Whether a request says who it is from: by a header, or to the app's authentication.

        The second is seen only where Starlette's `AuthenticationMiddleware`
        runs before this one.
        """
        carried = any(name in request.headers for name in self._credentials)
        return carried or signed_in_user(request) is not None

    def _unnamed(self, request: Request) -> bool:
        """Whether a security scheme of the matched route reads a header this was not told of.

        Nothing is kept for such a route, whether or not a request carries
        the header. A request is looked for before it is matched to a
        route: what was kept for a request without the header would be
        sent to the next one with it.
        """
        unnamed = [name for name in scheme_headers(request) if name not in self._known]
        if unnamed and not self._told_why:
            self._told_why = True
            say(
                logging.WARNING,
                "ResponseCacheMiddleware: responses of %s are not cached. A security scheme "
                "of the route reads %s, and the middleware was not told that it identifies "
                "a caller. Pass every request header your callers sign in with: "
                "credentials=%s. A request that carries one is then passed to the app, and "
                "the rest are cached. This is logged once.",
                route_scope(request),
                " and ".join(unnamed),
                json.dumps([*self._credentials, *unnamed]),
            )
        return bool(unnamed)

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
        self, whose: str | None, request: Request
    ) -> Callable[[Message, Sequence[tuple[str, str]]], bool]:
        """Make what says, from how a response starts, whether it could be kept at all."""

        def could_be_kept(start: Message, headers: Sequence[tuple[str, str]]) -> bool:
            if whose is None and (signed_in_user(request) is not None or self._unnamed(request)):
                # Authenticated inside this middleware, after the request was looked
                # for. Kept, what was made for that user would be sent to everyone.
                return False
            no = refused(start["status"], headers, for_one=whose is not None, varying=self._varying)
            if start.get("trailers") or no is not None:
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
        raise TypeError(msg + not_read(key))
    return key
