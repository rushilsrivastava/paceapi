"""One route whose responses are kept: how each request to it is answered."""

import hashlib
import inspect
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Final, NamedTuple, cast, final

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import Response

from paceapi._logs import say
from paceapi.cache._checks import entity_or_nobody
from paceapi.cache._declared import Chosen
from paceapi.cache._handle import Handle
from paceapi.cache._http import Come, asked, cache_status, not_modified
from paceapi.cache._kept import Kept, KeptResponses
from paceapi.cache._keys import arguments
from paceapi.cache._names import Place
from paceapi.cache._values import Codec
from paceapi.integrations._caller_key import CallerKey
from paceapi.integrations._callers import NOBODY, Caller
from paceapi.integrations._endpoints import is_async_endpoint
from paceapi.integrations._hidden import Hidden
from paceapi.integrations._kept_responses import (
    Headers,
    Said,
    built,
    dressed,
    headers_of,
    rebuilt,
    says_public,
    without_a_body,
)
from paceapi.integrations._response_options import SAFE
from paceapi.integrations._routes import query_asked, route_kept
from paceapi.integrations._unkept import Refused, Unkept

_NOT_MODIFIED: Final = 304

_SAID_OF_IT_ALL: Final = ("cache-control", "vary")
"""Headers that speak for a whole response, whoever put them on it."""


class Asking(NamedTuple):
    """A request nothing is kept for yet, and what it takes to keep what is made of it.

    Attributes:
        target: The handle of whoever the request is about, or `None` if
            nothing is to be read or kept for it.
        where: Where its response would be kept.
        seen: The tokens as they were when it was looked for, or `None` if
            the store could not be read.
        come: How the response will have been come by.
        who: Who the request was from as it was looked for, where that
            tells one kept response of the route from another.
    """

    target: Handle | None
    where: Place | None
    seen: tuple[str, ...] | None
    come: Come
    who: Caller = NOBODY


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
        said: Said,
        caller: CallerKey | None = None,
    ) -> None:
        self._handle = handle
        self._resource = resource
        self._endpoint = endpoint
        self._is_async = is_async_endpoint(endpoint)
        self._own = own
        self._owner = owner
        self._caller = caller
        self.hidden = Hidden(endpoint, () if caller is None else caller.parameters)
        self._entity_of = entity_of
        self._key_of = key_of
        self._keep = keep
        self._codec = Codec(KeptResponses(), None, handle.how.schema)
        self._said = said
        self._unkept = Unkept(owner)
        self._told_public = False
        self._told_why = False

    async def answer(self, args: tuple[object, ...], kwargs: dict[str, object]) -> object:
        """Answer one request: with what is kept, or with what the endpoint makes of it."""
        request, out = self.hidden.taken(args, kwargs)
        if self._caller is not None:
            await self._caller.ask(request, kwargs)
        if request.method not in self._said.allowed:
            return await self._call(args, kwargs)
        kept, asking = await self.look(request, out, arguments(self._own, args, kwargs))
        if asking is None:
            return kept
        before = headers_of(out)
        made = await self._call(args, kwargs)
        return await self.keep(asking, made, request, out, before)

    async def look(
        self, request: Request, out: Response | None, given: dict[str, object]
    ) -> tuple[object, "Asking | None"]:
        """Look for what is kept for a request.

        Args:
            request: The request.
            out: The response FastAPI made for headers to be put on.
            given: The endpoint's arguments, by name.

        Returns:
            What answers the request from what is kept, and `None`; or
            `None`, and what it takes to keep what the endpoint makes of
            it, for [`keep`][paceapi.integrations._kept_route.KeptRoute.keep].
        """
        # Read once. Read again further on, it may have been turned on meanwhile, and a
        # caller taken as known while it was off would then be kept for.
        on = self._handle.backend.enabled
        said = self._to(request)
        target = self._for(request, given, said, on=on)
        if target is not None and not on:
            # The cache is off: the endpoint answers, as for a request nothing is kept for.
            target.backend.tell((target.name, target.entity, self._resource), "skip")
            target = None
        wants = asked(request.headers.getlist("cache-control"), request.headers.getlist("pragma"))
        if target is None or wants.unkept:
            return None, Asking(None, None, None, "bypass")
        who = NOBODY if said.shared else said.caller(request)
        told = self._told_by(request, given, who)
        where = target.place(self._resource, route_kept(request), told)
        if wants.anew:
            # Read for the tokens alone: what is made now is kept under them.
            _, seen, _ = await target.backend.read(where)
            target.backend.tell(where.about, "miss")
            return None, Asking(target, where, seen, "request", who)
        found = await target.look(where, self._codec)
        if found.there:
            there = cast("Kept", found.value)
            # FastAPI leaves what is on `out` off a response the endpoint built itself. On
            # one it makes, a header the endpoint set stands for whatever was there under
            # its name: that is how a header is set, and both were not sent when it was made.
            theirs = {name for name, _ in there.headers}
            mine = [pair for pair in headers_of(out) if not there.built and pair[0] not in theirs]
            return self._sent(there, request, mine, "hit", ttl=found.fresh_for), None
        return None, Asking(target, where, found.seen, "miss", who)

    async def keep(
        self,
        asking: "Asking",
        made: object,
        request: Request,
        out: Response | None,
        before: Headers,
    ) -> object:
        """Keep what an endpoint made of a request, if it is to be kept, and answer with it.

        A value the endpoint returned is made the response FastAPI would
        make of it, and that response is kept and sent.

        Args:
            asking: What `look` gave for the request.
            made: What the endpoint returned.
            request: The request.
            out: The response FastAPI made for headers to be put on.
            before: What was on `out` before the endpoint ran.

        Raises:
            fastapi.exceptions.ResponseValidationError: If the endpoint
                returned what its route's response model refuses.
        """
        if asking.target is None or asking.where is None:
            return self._passed_on(made, out, request, asking.come)
        who, said = asking.who, self._to(request)
        if not said.shared and said.caller(request) != who:
            # Signed in, or out, while the endpoint ran. Where the response would be kept
            # was settled before, for who the request was from then: it is not theirs.
            return self._passed_on(made, out, request, asking.come)
        # What is kept is one caller's own where its request said who that is, and the
        # route does not share its responses.
        for_one = said.private or (who.signed and not said.shared)
        mine: Headers = ()
        if isinstance(made, Response):
            sending = made
            kept = built(made, for_one=for_one, varying=said.told_apart_by)
        else:
            if out is None:
                # Not called by FastAPI, and not a response: Starlette will say so.
                return self._passed_on(made, None, request, asking.come)
            from paceapi.integrations._rendered import rendered  # noqa: PLC0415 - needs FastAPI

            sent = await rendered(request, made, out, is_async=self._is_async, owner=self._owner)
            if sent is None:
                return self._passed_on(made, out, request, asking.come)
            sending = sent
            # What the endpoint put on its response is kept with it. What was there before
            # it ran was put there for this request alone, as a rate limit's is: it is not
            # kept, but what is left of it that says whether to keep the response is heeded.
            mine = headers_of(out)
            kept = built(
                sending,
                for_one=for_one,
                varying=said.told_apart_by,
                also=[pair for pair in mine if pair not in before],
                heeded=[pair for pair in mine if pair[0] in _SAID_OF_IT_ALL],
                own=False,
            )
            sending.headers.raw.extend(out.headers.raw)  # as FastAPI does
        if isinstance(kept, Refused):
            self._unkept.tell(kept)
            return self._passed_on(sending, None, request, asking.come)
        life = asking.target.how.spread(self._keep)
        stored = asking.seen is not None and await asking.target.backend.write(
            asking.where, self._codec.pack(kept), seen=asking.seen, ttl=life, must=False
        )
        mine = [pair for pair in mine if pair not in kept.headers]
        # What could not be kept here has no time left here: a client is not told to keep
        # what an invalidation may have overtaken while it was being made.
        left = life if stored else 0.0
        return self._sent(kept, request, mine, asking.come, stored=stored, ttl=left, made=sending)

    def _to(self, request: Request) -> Said:
        """What the route says of its responses to one request, and whom its cache's key named."""
        said = self._said.to(request)
        if self._caller is None:
            return said
        return replace(said, by_key=self._caller.named(request))

    def _for(
        self, request: Request, given: dict[str, object], said: Said, *, on: bool
    ) -> Handle | None:
        """The handle of whoever a request is about, or `None` for a request nothing is kept for.

        That is a signed request that nothing tells from another caller's,
        on a route that keeps each caller's own while the cache is `on`;
        and one that is about nobody, on a route with an entity: its
        entity is `None`, or blank text.
        """
        about = (self._handle.name, None, self._resource)
        if on and not said.shared and said.caller(request).apart is None:
            # Kept, it would be sent to the next caller who signed in the same way.
            self._tell_why(said, request)
            self._handle.backend.tell(about, "skip")
            return None
        if self._entity_of is None:
            return self._handle
        entity = entity_or_nobody(self._entity_of(given))
        if entity is None:
            # Kept under a placeholder, it would be sent to the next caller with no entity.
            self._handle.backend.tell(about, "skip")
            return None
        return self._handle.narrowed(entity)

    def _tell_why(self, said: Said, request: Request) -> None:
        if self._told_why:
            return
        self._told_why = True
        carried = [name for name in said.unnamed if name in request.headers]
        if said.by_key is not None:
            say(
                logging.WARNING,
                "%s(): a request was not cached. The cache's caller= key named who it is "
                "from, and the scopes Starlette's AuthenticationMiddleware gave the request "
                "are not strings, so the cache cannot tell what the request is allowed. Use "
                "scopes that are strings. This is logged once for each route.",
                self._owner,
            )
        elif carried:
            say(
                logging.WARNING,
                "%s(): a request that carries %s was not cached. A security scheme of the "
                "route reads that header, and the cache was not told that it identifies a "
                "caller. To cache a response for each caller, name every request header your "
                "callers sign in with: Cache(credentials=%s). To cache one response for every "
                "caller, pass shared=True to @response. This is logged once for each route.",
                self._owner,
                " and ".join(carried),
                json.dumps([*said.credentials, *said.unnamed]),
            )
        else:
            say(
                logging.WARNING,
                "%s(): a signed-in request was not cached, because the cache does not know "
                "what identifies a caller. To cache a response for each caller, name the "
                "request headers your callers sign in with, such as "
                'Cache(credentials=["Authorization", "Cookie"]), or use Starlette\'s '
                "AuthenticationMiddleware with a user class whose identity is a string, an "
                "integer or a UUID, and with scopes that are strings. To cache one response "
                "for every caller, pass "
                "shared=True to @response. This is logged once for each route.",
                self._owner,
            )

    def _dressed(
        self, response: Response, request: Request, status: str, tag: str | None, left: float = 0.0
    ) -> Response:
        """Put on a response what the route says of it, for the request it answers."""
        said = self._to(request)
        who = said.caller(request)
        signed = who.signed
        if signed and not self._told_public and says_public(response):
            self._told_public = True
            say(
                logging.WARNING,
                "%s() says its response is public (Cache-Control), and the request it answers "
                "says who it is from. It is sent as private instead: a cache between here and "
                "the caller does not check who is asking. This is logged once for each route.",
                self._owner,
            )
        # Known by the app's own user alone, a request carries no header a browser's cache
        # could tell from the next user's: what it stored, it could show to them.
        storable = said.shared or not signed or who.by_header
        told = left if said.timed(request, signed=signed) else None
        return dressed(response, said, status, tag, signed=signed, storable=storable, left=told)

    def _told_by(self, request: Request, given: dict[str, object], who: Caller) -> str:
        """What tells one kept response of a route from another, in a few characters.

        The request's path parameters, what the route reads of its query
        with the names in order, and the headers the route says its
        response depends on. Unless the
        route's responses are shared, also who the request is from: each
        caller's are kept apart, and so are those of requests that are
        from nobody. Then what `key=` picks from the
        endpoint's arguments, and nothing else of them: a session or a
        client among them never reaches the key.
        """
        read = query_asked(request, self.hidden.added)
        asked = request.query_params.multi_items()
        if read is not None:
            # What no one declares is handed to no one: it asks for nothing else.
            asked = [pair for pair in asked if pair[0] in read]
        told: list[object] = [
            sorted((name, str(value)) for name, value in request.path_params.items()),
            sorted(asked, key=lambda pair: pair[0]),
            [request.headers.getlist(name) for name in self._said.varying],
            None if self._said.shared else who.apart,
        ]
        if self._key_of is not None:
            told.append(self._key_of(given))
        written = json.dumps(told, separators=(",", ":")).encode()
        return hashlib.sha256(written).hexdigest()[:32]

    async def _call(self, args: tuple[object, ...], kwargs: dict[str, object]) -> object:
        if self._is_async:
            return await cast("Awaitable[object]", self._endpoint(*args, **kwargs))
        return await run_in_threadpool(self._endpoint, *args, **kwargs)

    def _sent(  # noqa: PLR0913 - how it was come by, in the header's own terms
        self,
        kept: Kept,
        request: Request,
        mine: Headers,
        come: Come,
        *,
        stored: bool = False,
        ttl: float = 0.0,
        made: Response | None = None,
    ) -> Response:
        """Answer a request with what is kept.

        Args:
            kept: The response as it is kept.
            request: The request.
            mine: What was put on this request's own response and is not
                kept: FastAPI sends it with a response it makes itself.
            come: How the response was come by.
            stored: Whether one that was made has been kept.
            ttl: How many seconds it has left here: one that was kept, of
                its time; one made and kept just now, all of it; and one
                that could not be kept, none.
            made: The response, if it was made just now.
        """
        status = cache_status(come, stored=stored, ttl=ttl)
        validators = request.headers.getlist("if-none-match")
        if request.method in SAFE and not_modified(validators, kept.etag):
            headers = without_a_body([*kept.headers, *mine])
            unchanged = rebuilt(_NOT_MODIFIED, b"", headers)
            return self._dressed(unchanged, request, status, kept.etag, ttl)
        if made is None:
            made = rebuilt(kept.status, kept.payload, [*kept.headers, *mine])
        return self._dressed(made, request, status, kept.etag, ttl)

    def _passed_on(
        self, made: object, out: Response | None, request: Request, come: Come
    ) -> object:
        """Hand on what an endpoint returned and nothing is kept of, saying how it was come by."""
        onto = made if isinstance(made, Response) else out
        if onto is not None:
            self._dressed(onto, request, cache_status(come), None)
        return made

    @property
    def credentials(self) -> tuple[str, ...]:
        """The request headers the route's cache takes to say who a request is from."""
        return self._said.credentials

    def answers_for(self, varying: tuple[str, ...], *, private: bool) -> None:
        """Have the route tell responses apart by these headers and by nothing else of a request.

        For what stands in front of the route and has decided already which
        requests may be answered from what is kept, as the middleware has.

        Args:
            varying: The request headers its responses depend on.
            private: Whether every response is for one caller.
        """
        self._said = replace(
            self._said,
            varying=varying,
            private=private,
            credentials=(),
            shared=True,
            decided=True,
            # For anyone, what tells them apart here is the address, which a client sees
            # too. A caller's own are told apart by a key, which it does not.
            picked_by=None if private else (),
        )
