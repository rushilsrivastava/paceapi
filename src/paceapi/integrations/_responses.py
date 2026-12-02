"""Keeping a route's response: what `Namespace.response` does.

Nothing here needs FastAPI. The request and the response are Starlette's,
which FastAPI hands to an endpoint that asks for them, and a plain
Starlette endpoint is handed the request anyway.
"""

import functools
import hashlib
import inspect
import json
from collections.abc import Awaitable, Callable, Sequence
from typing import Final, cast, final

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import Response

from paceapi._signatures import evaluated
from paceapi.cache._checks import entity_text, named, yes_or_no
from paceapi.cache._declared import Chosen, Key, Scope, chosen, keyed, one_scope, returned, typed
from paceapi.cache._handle import Handle
from paceapi.cache._http import Come, asked, cache_control, cache_status, etag, not_modified, vary
from paceapi.cache._kept import Kept, KeptResponses
from paceapi.cache._keys import arguments
from paceapi.cache._values import Codec
from paceapi.cache.decorators import AsyncFunction, EndpointDecorator
from paceapi.integrations._hidden import Hidden
from paceapi.integrations._kept_responses import (
    Headers,
    built,
    headers_of,
    may_be_kept,
    put,
    rebuilt,
)
from paceapi.integrations._response_options import SAFE, header_names, methods_kept, whole
from paceapi.integrations._routes import route_scope

_NOT_MODIFIED: Final = 304


def response(  # noqa: PLR0913 - each option is independent and keyword-only
    handle: Handle,
    resource: str,
    *,
    scope: Scope | None,
    key: Key | None,
    keep: float,
    kind: type[object] | None,
    client_ttl: float | None,
    private: bool,
    vary: Sequence[str],
    methods: Sequence[str],
) -> EndpointDecorator:
    """Make the decorator that `Namespace.response` returns.

    Raises:
        TypeError: If an option is of the wrong kind, or `methods` names a
            method with a body and there is no `key`.
        ValueError: If `client_ttl` is less than zero, `vary` names `*`,
            or `methods` names nothing.
    """
    named("resource", resource)
    one_scope(handle, scope)
    said = cache_control(private=yes_or_no("private", private), client_ttl=whole(client_ttl))
    varying, allowed = header_names(vary), methods_kept(methods, key)

    def decorate(endpoint: Callable[..., object]) -> AsyncFunction[..., object]:
        if inspect.isclass(endpoint) or not callable(endpoint):
            msg = f"response() goes on a function, the endpoint itself; got {endpoint!r}."
            raise TypeError(msg)
        owner: str = getattr(endpoint, "__name__", type(endpoint).__name__)
        own = evaluated(endpoint)
        declared = typed(kind) if kind is not None else returned(endpoint, owner)
        if isinstance(declared, type) and issubclass(declared, Response):
            declared = None  # the endpoint builds its responses, and their bytes are kept
        route = _Route(
            handle,
            resource,
            endpoint,
            own,
            entity_of=None if scope is None else chosen("scope", scope, own, owner),
            key_of=None if key is None else keyed(key, own, owner),
            keep=keep,
            kind=declared,
            said=said,
            private=private,
            varying=varying,
            allowed=allowed,
        )

        @functools.wraps(endpoint)
        async def wrapper(*args: object, **kwargs: object) -> object:
            return await route.answer(args, kwargs)

        vars(wrapper)["__signature__"] = route.hidden.signature
        return wrapper

    return cast("EndpointDecorator", decorate)


@final
class _Route:
    """One route whose responses are kept, and how each request to it is answered."""

    def __init__(  # noqa: PLR0913 - what the decorator was told, handed over once
        self,
        handle: Handle,
        resource: str,
        endpoint: Callable[..., object],
        own: inspect.Signature,
        *,
        entity_of: Chosen | None,
        key_of: Callable[[dict[str, object]], str] | None,
        keep: float,
        kind: type[object] | None,
        said: str | None,
        private: bool,
        varying: tuple[str, ...],
        allowed: frozenset[str],
    ) -> None:
        self._handle = handle
        self._resource = resource
        self._endpoint = endpoint
        self._is_async = inspect.iscoroutinefunction(endpoint)
        self._own = own
        self.hidden = Hidden(endpoint)
        self._entity_of = entity_of
        self._key_of = key_of
        self._keep = keep
        self._kind = kind
        self._inner = handle.how.serializer
        self._codec = Codec(KeptResponses(self._inner), kind, handle.how.schema)
        self._said = said
        self._private = private
        self._varying = varying
        self._allowed = allowed

    async def answer(self, args: tuple[object, ...], kwargs: dict[str, object]) -> object:
        """Answer one request: with what is kept, or with what the endpoint makes of it."""
        request, out = self.hidden.taken(args, kwargs)
        if request.method not in self._allowed:
            return await self._call(args, kwargs)
        given = arguments(self._own, args, kwargs)
        target = self._for(given)
        wants = asked(request.headers.getlist("cache-control"), request.headers.getlist("pragma"))
        if target is None or wants.unkept:
            return _passed_on(await self._call(args, kwargs), out, "bypass")
        where = target.place(self._resource, route_scope(request), self._told_by(request, given))
        if wants.anew:
            # Read for the tokens alone: what is made now is kept under them.
            _, seen, _ = await target.backend.read(where)
            target.backend.tell(where.about, "miss")
        else:
            found = await target.look(where, self._codec)
            if found.there:
                status = cache_status("hit", ttl=found.fresh_for)
                return self._sent(cast("Kept", found.value), request, out, status, made=None)
            seen = found.seen
        come: Come = "request" if wants.anew else "miss"
        before = headers_of(out)
        made = await self._call(args, kwargs)
        kept = self._to_keep(made, out, before, target)
        if kept is None:
            return _passed_on(made, out, come)
        life = target.how.spread(self._keep)
        stored = seen is not None and await target.backend.write(
            where, self._codec.pack(kept), seen=seen, ttl=life, must=False
        )
        return self._sent(kept, request, out, cache_status(come, stored=stored), made=made)

    def _for(self, given: dict[str, object]) -> Handle | None:
        """The handle of whoever a request is about, or `None` if it is about nobody."""
        if self._entity_of is None:
            return self._handle
        entity = self._entity_of(given)
        if entity is None:
            # Kept under a placeholder, it would be sent to the next caller with no entity.
            self._handle.backend.tell((self._handle.name, None, self._resource), "skip")
            return None
        return self._handle.narrowed(entity_text(entity))

    def _told_by(self, request: Request, given: dict[str, object]) -> str:
        """What tells one kept response of a route from another, in a few characters.

        The request's path parameters, its query with the names in order,
        and the headers the route says its response depends on. Then what
        `key=` picks from the endpoint's arguments, and nothing else of
        them: a session or a client among them never reaches the key.
        """
        told: list[object] = [
            sorted((name, str(value)) for name, value in request.path_params.items()),
            sorted(request.query_params.multi_items(), key=lambda pair: pair[0]),
            [request.headers.getlist(name) for name in self._varying],
        ]
        if self._key_of is not None:
            told.append(self._key_of(given))
        written = json.dumps(told, separators=(",", ":")).encode()
        return hashlib.sha256(written).hexdigest()[:32]

    async def _call(self, args: tuple[object, ...], kwargs: dict[str, object]) -> object:
        if self._is_async:
            return await cast("Awaitable[object]", self._endpoint(*args, **kwargs))
        return await run_in_threadpool(self._endpoint, *args, **kwargs)

    def _to_keep(
        self, made: object, out: Response | None, before: Headers, target: Handle
    ) -> Kept | None:
        """What to keep of what an endpoint returned, or `None` to keep nothing."""
        for_one = self._private or target.entity is not None
        if isinstance(made, Response):
            return built(made, for_one=for_one)
        if out is None:
            return None  # not called by FastAPI, and not a response: Starlette will say so
        # What the endpoint put on its response is sent again with the value. What was
        # there before it ran was put there for this request alone, as a rate limit's is.
        added = tuple(pair for pair in headers_of(out) if pair not in before)
        status = cast("int | None", out.status_code) or 0
        if not may_be_kept(status or 200, added, for_one=for_one):
            return None
        try:
            payload = self._inner.dumps(made, self._kind)
        except Exception as error:  # noqa: BLE001 - sent all the same, and told
            about = (target.name, target.entity, self._resource)
            target.backend.failed(about, "set", error, what="serializer")
            return None
        return Kept(status, added, etag(payload, weak=True), payload, made)

    def _sent(
        self, kept: Kept, request: Request, out: Response | None, status: str, *, made: object
    ) -> object:
        """Give FastAPI, or Starlette, what answers a request from what is kept.

        Args:
            kept: The response as it is kept.
            request: The request.
            out: The response FastAPI made for headers to be put on.
            status: The `Cache-Status` of this sending.
            made: What the endpoint returned just now, or `None` if it was
                not called.
        """
        have = dict(kept.headers)
        ours = [("etag", kept.etag)]
        if "cache-control" not in have and self._said is not None:
            ours.append(("cache-control", self._said))
        varied = vary(have.get("vary"), self._varying)
        if varied is not None:
            ours.append(("vary", varied))
        ours.append(("cache-status", status))
        validators = request.headers.getlist("if-none-match")
        if request.method in SAFE and not_modified(validators, kept.etag):
            lasting = [pair for pair in kept.headers if not pair[0].startswith("content-")]
            return rebuilt(_NOT_MODIFIED, b"", lasting, ours)
        if isinstance(made, Response):
            put(made, ours)
            return made
        if kept.built:
            return rebuilt(kept.status, kept.payload, kept.headers, ours)
        # A value: FastAPI makes the response of it, with what is put on `out`.
        sending = cast("Response", out)
        if made is None:
            for name, value in kept.headers:
                sending.headers.append(name, value)
            if kept.status:
                sending.status_code = kept.status
        put(sending, ours)
        return kept.value if made is None else made


def _passed_on(made: object, out: Response | None, come: Come) -> object:
    """Hand on what an endpoint returned and nothing is kept of, saying how it was come by."""
    onto = made if isinstance(made, Response) else out
    if onto is not None:
        onto.headers["cache-status"] = cache_status(come, after=onto.headers.get("cache-status"))
    return made
