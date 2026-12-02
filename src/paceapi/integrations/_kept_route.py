"""One route whose responses are kept: how each request to it is answered."""

import hashlib
import inspect
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import KW_ONLY, dataclass
from typing import Final, cast, final

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import Response

from paceapi.cache._checks import entity_text
from paceapi.cache._declared import Chosen
from paceapi.cache._handle import Handle
from paceapi.cache._http import Come, asked, cache_status, directives, etag, not_modified, vary
from paceapi.cache._kept import Kept, KeptResponses
from paceapi.cache._keys import arguments
from paceapi.cache._values import Codec
from paceapi.integrations._endpoints import is_async_endpoint
from paceapi.integrations._hidden import Hidden
from paceapi.integrations._kept_responses import (
    Headers,
    all_of,
    built,
    headers_of,
    lasting,
    may_be_kept,
    rebuilt,
    without_a_body,
)
from paceapi.integrations._response_options import SAFE
from paceapi.integrations._routes import route_scope

_NOT_MODIFIED: Final = 304

_UNMADE: Final = object()
"""In place of what an endpoint returned, where it was not called."""

_SAID_OF_IT_ALL: Final = ("cache-control", "vary")
"""Headers that speak for a whole response, whoever put them on it."""

_logger = logging.getLogger("paceapi")


@final
@dataclass(frozen=True, slots=True)
class Said:
    """What a route says of its responses, to the clients and caches they pass.

    Attributes:
        cache_control: The `Cache-Control` of a response that is kept, if
            nothing else has given it one.
        private: Whether every response is for one user.
        varying: The request headers the responses depend on.
        allowed: The methods whose responses are kept.
        outside: The request headers that put a request outside what the
            route keeps: those that say who it is from, where nothing
            tells one caller's response from another's.
    """

    cache_control: str | None
    _: KW_ONLY
    private: bool
    varying: tuple[str, ...]
    allowed: frozenset[str]
    outside: tuple[str, ...]


@final
class KeptRoute:
    """One route whose responses are kept, and how each request to it is answered.

    Attributes:
        hidden: What the route's wrapper says it takes, and how it finds
            the request in a call.
    """

    def __init__(  # noqa: PLR0913 - what the decorator was told, handed over once
        self,
        handle: Handle,
        resource: str,
        endpoint: Callable[..., object],
        own: inspect.Signature,
        owner: str,
        *,
        entity_of: Chosen | None,
        key_of: Callable[[dict[str, object]], str] | None,
        keep: float,
        kind: type[object] | None,
        said: Said,
    ) -> None:
        self._handle = handle
        self._resource = resource
        self._endpoint = endpoint
        self._is_async = is_async_endpoint(endpoint)
        self._own = own
        self._owner = owner
        self.hidden = Hidden(endpoint)
        self._entity_of = entity_of
        self._key_of = key_of
        self._keep = keep
        self._kind = kind
        self._inner = handle.how.serializer
        self._codec = Codec(KeptResponses(self._inner), kind, handle.how.schema)
        self._said = said
        self._told_why = False

    async def answer(self, args: tuple[object, ...], kwargs: dict[str, object]) -> object:
        """Answer one request: with what is kept, or with what the endpoint makes of it."""
        request, out = self.hidden.taken(args, kwargs)
        if request.method not in self._said.allowed:
            return await self._call(args, kwargs)
        given = arguments(self._own, args, kwargs)
        target = self._for(request, given)
        if target is not None and not target.backend.enabled:
            # The cache is off: the endpoint answers, as for a request nothing is kept for.
            target.backend.tell((target.name, target.entity, self._resource), "skip")
            target = None
        wants = asked(request.headers.getlist("cache-control"), request.headers.getlist("pragma"))
        if target is None or wants.unkept:
            return self._passed_on(await self._call(args, kwargs), out, "bypass")
        where = target.place(self._resource, route_scope(request), self._told_by(request, given))
        if wants.anew:
            # Read for the tokens alone: what is made now is kept under them.
            _, seen, _ = await target.backend.read(where)
            target.backend.tell(where.about, "miss")
        else:
            found = await target.look(where, self._codec)
            if found.there:
                there = cast("Kept", found.value)
                return self._sent(there, request, out, "hit", ttl=found.fresh_for)
            seen = found.seen
        come: Come = "request" if wants.anew else "miss"
        before = headers_of(out)
        made = await self._call(args, kwargs)
        kept = self._to_keep(made, out, before, target)
        if kept is None:
            return self._passed_on(made, out, come)
        life = target.how.spread(self._keep)
        stored = seen is not None and await target.backend.write(
            where, self._codec.pack(kept), seen=seen, ttl=life, must=False
        )
        return self._sent(kept, request, out, come, stored=stored, made=made)

    def _for(self, request: Request, given: dict[str, object]) -> Handle | None:
        """The handle of whoever a request is about, or `None` for a request nothing is kept for.

        That is one that says who it is from, on a route that keeps for
        anyone; and one that is about nobody, on a route with a scope.
        """
        about = (self._handle.name, None, self._resource)
        if any(name in request.headers for name in self._said.outside):
            self._tell_why()
            self._handle.backend.tell(about, "skip")
            return None
        if self._entity_of is None:
            return self._handle
        entity = self._entity_of(given)
        if entity is None:
            # Kept under a placeholder, it would be sent to the next caller with no entity.
            self._handle.backend.tell(about, "skip")
            return None
        return self._handle.narrowed(entity_text(entity))

    def _tell_why(self) -> None:
        if not self._told_why:
            self._told_why = True
            _logger.warning(
                "%s() is behind @response with nothing to say whose each response is, and a "
                "request to it says who it is from (an Authorization or Cookie header). Such "
                "requests are answered by the endpoint and nothing is kept for them: kept, one "
                "caller's response would be sent to the next. Say whose it is with scope=, or "
                "what tells callers apart with key= or vary=; or shared=True, if everyone who "
                "is let in is sent the same. This is logged once for each route.",
                self._owner,
            )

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
            [request.headers.getlist(name) for name in self._said.varying],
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
        for_one, varying = target.entity is not None, self._said.varying
        if isinstance(made, Response):
            return built(made, for_one=for_one, varying=varying)
        if out is None:
            return None  # not called by FastAPI, and not a response: Starlette will say so
        # What the endpoint put on its response is sent again with the value. What was
        # there before it ran was put there for this request alone, as a rate limit's
        # is: it is not kept, but what it says of keeping the response is heeded.
        added = tuple(pair for pair in headers_of(out) if pair not in before)
        heeded = [*added, *(pair for pair in before if pair[0] in _SAID_OF_IT_ALL)]
        status = cast("int | None", out.status_code) or 0
        if not may_be_kept(status or 200, heeded, for_one=for_one, varying=varying):
            return None
        try:
            payload = self._inner.dumps(made, self._kind)
        except Exception as error:  # noqa: BLE001 - sent all the same, and told
            about = (target.name, target.entity, self._resource)
            target.backend.failed(about, "set", error, what="serializer")
            return None
        return Kept(status, lasting(added), etag(payload, weak=True), payload, made)

    def _sent(  # noqa: PLR0913 - how it was come by, in the header's own terms
        self,
        kept: Kept,
        request: Request,
        out: Response | None,
        come: Come,
        *,
        stored: bool = False,
        ttl: float = 0.0,
        made: object = _UNMADE,
    ) -> object:
        """Give FastAPI, or Starlette, what answers a request from what is kept.

        Args:
            kept: The response as it is kept.
            request: The request.
            out: The response FastAPI made for headers to be put on.
            come: How the response was come by.
            stored: Whether one that was made has been kept.
            ttl: How long one that was kept has left.
            made: What the endpoint returned just now, if it was called.
        """
        status = cache_status(come, stored=stored, ttl=ttl)
        again = made is _UNMADE or kept.built
        validators = request.headers.getlist("if-none-match")
        if request.method in SAFE and not_modified(validators, kept.etag):
            # What was put on this request's response goes with it, as it would have.
            mine = [] if kept.built else headers_of(out)
            headers = without_a_body([*mine, *(kept.headers if again else ())])
            return self._dressed(rebuilt(_NOT_MODIFIED, b"", headers), status, kept.etag)
        if isinstance(made, Response):
            return self._dressed(made, status, kept.etag)
        if kept.built:
            sending = rebuilt(kept.status, kept.payload, kept.headers)
            return self._dressed(sending, status, kept.etag)
        # A value: FastAPI makes the response of it, with what is put on `out`.
        onto = cast("Response", out)
        if again:
            for name, value in kept.headers:
                onto.headers.append(name, value)
            if kept.status:
                onto.status_code = kept.status
        self._dressed(onto, status, kept.etag)
        return kept.value if again else made

    def _passed_on(self, made: object, out: Response | None, come: Come) -> object:
        """Hand on what an endpoint returned and nothing is kept of, saying how it was come by."""
        onto = made if isinstance(made, Response) else out
        if onto is not None:
            self._dressed(onto, cache_status(come), None)
        return made

    def _dressed(self, response: Response, status: str, tag: str | None) -> Response:
        """Put on a response what the route says of it, and how this cache came by it.

        A `Cache-Control` that is there already stands, with `private`
        added if the route says so and it does not. A response that is
        not kept is not said to be good for any length of time. What the
        response varies by already is added to, never replaced.

        Args:
            response: The response.
            status: Its `Cache-Status`, as far as this cache goes.
            tag: Its entity tag, or `None` for a response that is not kept.
        """
        have = headers_of(response)
        controls = all_of(have, "cache-control")
        if not controls:
            ours = self._said.cache_control if tag is not None else None
            ours = ours or ("private" if self._said.private else None)
            if ours is not None:
                response.headers["cache-control"] = ours
        elif self._said.private and "private" not in directives(controls):
            response.headers["cache-control"] = ", ".join([*controls, "private"])
        varied = vary(", ".join(all_of(have, "vary")) or None, self._said.varying)
        if varied is not None:
            response.headers["vary"] = varied
        if tag is not None:
            response.headers["etag"] = tag
        theirs = all_of(have, "cache-status")
        response.headers["cache-status"] = ", ".join([status, *theirs])
        return response
