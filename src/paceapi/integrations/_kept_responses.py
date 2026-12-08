"""Which responses are kept, as what, and how a kept one is built again."""

from collections.abc import Buffer, Sequence
from dataclasses import KW_ONLY, dataclass, replace
from typing import Final, cast, final

from starlette.requests import HTTPConnection
from starlette.responses import Response

from paceapi.cache._http import cache_control, directives, etag, is_private, members, vary
from paceapi.cache._kept import Kept
from paceapi.integrations._callers import NOBODY, Caller, caller, scheme_headers
from paceapi.integrations._unkept import Refused

type Headers = Sequence[tuple[str, str]]
"""A response's headers, names in lower case."""

HELD: Final = "paceapi.held"
"""Where a request's scope says its response is held further out, by a middleware that
keeps it: what holds a response tells a client how long it is good for."""


@final
@dataclass(frozen=True, slots=True)
class Said:
    """What a route says of its responses, to the clients and caches they pass.

    Attributes:
        client_ttl: How many seconds a client may keep a response that is
            kept, if nothing else has said, or `None` for as long as it
            is kept here.
        private: Whether every response is for one caller, whatever its
            request carries.
        varying: The request headers the responses depend on.
        allowed: The methods whose responses are kept.
        credentials: The request headers that say who a request is from.
            A request that carries one is signed.
        named: Whether the cache was told of those headers. Told, what
            they carry tells one caller's responses from another's. Not
            told, they say only that a request is from someone.
        shared: Whether one response is kept for everyone, signed or not.
            Otherwise who a signed request is from is part of what tells
            kept responses apart.
        decided: Whether who a request is from was seen to before the
            route, as the middleware does. No request is signed then.
        unnamed: The request headers that a FastAPI security scheme of
            the route a request matched reads, and that are not among
            `credentials`. A request that carries one is signed, and
            nothing tells it from another caller's. Known for one
            request at a time: see `to`.
        by_key: Who the cache's own key says a request is from, or
            `None` where the cache has no such key or it named nobody.
            A caller it names has their responses told apart by that
            name, and not by what the credential headers carry. Known
            for one request at a time.
        picked_by: The endpoint's arguments the route's entity is worked
            out from, and none for a route without one. `None` where
            something tells its responses apart that no client can see:
            a `key=`, or the key a middleware keeps each caller's by.
    """

    client_ttl: float | None
    _: KW_ONLY
    private: bool
    varying: tuple[str, ...]
    allowed: frozenset[str]
    credentials: tuple[str, ...]
    named: bool
    shared: bool
    decided: bool = False
    unnamed: tuple[str, ...] = ()
    by_key: str | None = None
    picked_by: tuple[str, ...] | None = ()

    @property
    def told_apart_by(self) -> tuple[str, ...]:
        """The request headers that tell one kept response of the route from another."""
        if self.shared or self.by_key is not None:
            return self.varying
        return (*self.varying, *self.credentials, *self.unnamed)

    def to(self, request: HTTPConnection) -> "Said":
        """What the route says of its responses to one request, by the route it matched.

        One endpoint can answer for several routes, and a security scheme
        can be a router's or the app's: which headers the schemes read is
        known only for the route a request matched.
        """
        if self.decided:
            return self
        told = {name.lower() for name in self.credentials}
        unnamed = tuple(name for name in scheme_headers(request) if name not in told)
        return replace(self, unnamed=unnamed) if unnamed else self

    def timed(self, request: HTTPConnection, *, signed: bool) -> bool:
        """Whether a client is told how long to keep a response to a request, untold.

        A response for one caller is kept by that caller's own cache and
        by no other. One for anyone may be kept by a cache many callers
        share, which tells responses apart by the URL and by the headers
        in `Vary`. Told a time for a response that something else tells
        apart here, it would send one caller what was made for another.
        An entity read from the path is in the URL. A `key=` is not known
        to be, nor is an entity read from anything else. And a response
        that is held further out is told a time there.

        Args:
            request: The request.
            signed: Whether the request said who it was from.
        """
        if request.scope.get(HELD):
            return False
        if self.private or signed:
            return True
        seen = self.picked_by
        return seen is not None and all(name in request.path_params for name in seen)

    def caller(self, request: HTTPConnection) -> Caller:
        """Who a request is from, unless that was seen to before the route."""
        if self.decided:
            return NOBODY
        return caller(
            request,
            self.credentials,
            named=self.named,
            unnamed=self.unnamed,
            by_key=self.by_key,
        )


_NOT_KEPT: Final = frozenset(
    {
        "age",
        "cache-status",
        "connection",
        "content-length",
        "date",
        "etag",
        "keep-alive",
        "retry-after",
        "server",
        "transfer-encoding",
    }
)
"""Headers that belong to one sending of a response, or are written again each time."""

_OF_A_LIMIT: Final = ("x-ratelimit-", "ratelimit")
"""What the names of a rate limit's headers start with: they are about one request."""

_OF_THE_BODY: Final = frozenset(
    {"content-encoding", "content-language", "content-length", "content-range", "content-type"}
)
"""Headers that describe a body, and do not go with a response that has none."""

_PARTIAL: Final = 206


def headers_of(response: Response | None) -> list[tuple[str, str]]:
    """A response's headers as they stand, names in lower case."""
    if response is None:
        return []
    return [
        (name.decode("latin-1").lower(), value.decode("latin-1"))
        for name, value in response.raw_headers
    ]


def all_of(headers: Headers, name: str) -> list[str]:
    """Every value a header has, one for each line it is on."""
    return [value for each, value in headers if each == name]


def of_a_limit(name: str) -> bool:
    """Whether a header, named in lower case, is a rate limit's: about one request alone."""
    return name.startswith(_OF_A_LIMIT)


def lasting(headers: Headers) -> tuple[tuple[str, str], ...]:
    """The headers that are kept with a response and sent with it again."""
    return tuple(
        (name, value) for name, value in headers if name not in _NOT_KEPT and not of_a_limit(name)
    )


def without_a_body(headers: Headers) -> list[tuple[str, str]]:
    """The headers that go with a response that says "you have it", which has no body."""
    return [(name, value) for name, value in headers if name not in _OF_THE_BODY]


def refused(
    status: int, headers: Headers, *, for_one: bool, varying: Sequence[str]
) -> Refused | None:
    """Why a response is not one to keep, or `None` for one that is.

    Not one that did not succeed, or is part of something. Not one that
    says `no-store`, or `no-cache`, which is "ask me before this is used
    again"; nor one that says it is `private`, unless it is kept for one
    entity. Not one that sets a cookie: kept, it would hand one caller's
    cookie to the next. And not one that depends on a request header the
    route did not declare: kept, it would be sent to a request it was
    not made for.

    What a response says of itself is looked at before the rest: where it
    says not to keep it, nothing else about it is the route's to fix.

    Args:
        status: Its status code.
        headers: Its headers.
        for_one: Whether what is kept is kept apart for one entity.
        varying: The request headers the route says its responses depend on.
    """
    if not 200 <= status < 300 or status == _PARTIAL:  # noqa: PLR2004 - the 2xx statuses
        return Refused("status")
    said = directives(all_of(headers, "cache-control"))
    depends_on = [
        name.strip().lower() for line in all_of(headers, "vary") for name in line.split(",")
    ]
    if (
        "no-store" in said
        or "no-cache" in said
        or ("private" in said and not for_one)
        or "*" in depends_on
    ):
        return Refused("said")
    if all_of(headers, "set-cookie"):
        return Refused("cookie")
    declared = {name.lower() for name in varying}
    undeclared = [name for name in depends_on if name and name not in declared]
    return Refused("vary", undeclared[0]) if undeclared else None


def built(  # noqa: PLR0913 - a response, and what else bears on keeping it
    response: Response,
    *,
    for_one: bool,
    varying: Sequence[str],
    also: Headers = (),
    heeded: Headers = (),
    own: bool = True,
) -> Kept | Refused:
    """Keep a response, if it is one to keep, or say why it is not.

    One whose body is in memory, and which has nothing to do after it is
    sent: a streamed response is passed on as it is, and so is one with a
    background task, which would not run when the response is sent again.

    Args:
        response: The response.
        for_one: Whether what is kept is kept apart for one entity.
        varying: The request headers the route says its responses depend on.
        also: Headers that are kept with it beside its own: what the
            endpoint put on the response it was handed for them.
        heeded: Headers that are not kept with it, and still say whether
            it may be kept.
        own: Whether the endpoint built the response itself.
    """
    headers = [*headers_of(response), *also]
    no = refused(response.status_code, [*headers, *heeded], for_one=for_one, varying=varying)
    if no is not None:
        return no
    body: object = getattr(response, "body", None)
    if not isinstance(body, (bytes, memoryview)):
        return Refused("body")
    if response.background is not None:
        return Refused("background")
    theirs = all_of(headers, "etag")
    data = bytes(cast("Buffer", body))
    tag = theirs[0] if theirs else etag(data, weak=False)
    return Kept(response.status_code, lasting(headers), tag, data, built=own)


def rebuilt(status: int, body: bytes, headers: Headers) -> Response:
    """Build a response from a status, a body and the headers kept with them."""
    response = Response(body, status)
    for name, value in headers:
        response.headers.append(name, value)
    return response


def says_public(response: Response) -> bool:
    """Whether a response's own `Cache-Control` says that any cache may keep it."""
    return "public" in directives(all_of(headers_of(response), "cache-control"))


def _control(  # noqa: PLR0913 - what is known of one response, each a thing of its own
    controls: Sequence[str],
    said: Said,
    *,
    kept: bool,
    signed: bool,
    storable: bool,
    left: float | None,
) -> str | None:
    """The `Cache-Control` a response is sent with, or `None` to leave it as it is.

    Args:
        controls: The `Cache-Control` lines the response has already.
        said: What its route says of its responses.
        kept: Whether the response is kept here.
        signed: Whether its request said who it was from.
        storable: Whether whoever receives it may store it.
        left: How many seconds a kept response has left here, or `None`
            for one a client is told no time for unless the route says one.
    """
    if not controls:
        if not storable:
            return "private, no-store"
        for_one = said.private or signed
        # Told nothing, a client keeps it as long as it is kept here and no longer: what
        # is sent to it a while later is said to have that much less time.
        time = left if said.client_ttl is None else said.client_ttl
        if not kept or time is None:
            return "private" if for_one else None
        return cache_control(private=for_one, client_ttl=max(0.0, time))
    if signed:
        stand = [
            member
            for member in members(controls)
            if member.partition("=")[0].strip().lower() != "public"
        ]
        if not is_private(controls):
            stand.append("private")
        if not storable and "no-store" not in directives(controls):
            stand.append("no-store")
        return ", ".join(stand)
    if said.private and not is_private(controls):
        return ", ".join([*controls, "private"])
    return None


def dressed(  # noqa: PLR0913 - what is said of one response, each a thing of its own
    response: Response,
    said: Said,
    status: str,
    tag: str | None,
    *,
    signed: bool = False,
    storable: bool = True,
    left: float | None = None,
) -> Response:
    """Put on a response what the route says of it, and how this cache came by it.

    A response that is kept, and has no `Cache-Control`, is said to be
    good for the time the route says, or for as long as it has `left`
    here. A `Cache-Control` that is there already stands. One sent to a signed
    request has `private` added if it does not say so, and `public` taken
    out: a cache between here and the caller does not ask who a request
    is from. On a route whose every response is for one caller, `private`
    is added and nothing is taken out.
    A response that is not kept is not said to be good for any length of
    time. One that is not `storable` is said not to be stored at all,
    whatever `Cache-Control` it has already. What the response varies by
    already is added to, never replaced:
    by the headers that tell the route's responses apart, and for a signed
    request by the headers that say who it is from, so that a browser does
    not hand what it kept to a request that carries none.

    Args:
        response: The response.
        said: What its route says of its responses.
        status: Its `Cache-Status`, as far as this cache goes.
        tag: Its entity tag, or `None` for a response that is not kept.
        signed: Whether its request said who it was from.
        storable: Whether whoever receives it may store it. Not a
            response for one caller whose request carries nothing a cache
            further on could tell from the next caller's: given no length
            of time, a browser may still store it and guess one.
        left: How many seconds a kept response has left here, or `None`
            for one a client is told no time for unless the route says
            one: see `Said.timed`.
    """
    have = headers_of(response)
    control = _control(
        all_of(have, "cache-control"),
        said,
        kept=tag is not None,
        signed=signed,
        storable=storable,
        left=left,
    )
    if control is not None:
        response.headers["cache-control"] = control
    # Sent to a signed request, a response depends on who asked as far as anything
    # that keeps it further on can tell, whether or not the route shares it.
    by = (*said.varying, *said.credentials, *said.unnamed) if signed else said.told_apart_by
    varied = vary(", ".join(all_of(have, "vary")) or None, by)
    if varied is not None:
        response.headers["vary"] = varied
    if tag is not None:
        response.headers["etag"] = tag
    theirs = all_of(have, "cache-status")
    response.headers["cache-status"] = ", ".join([*theirs, status])
    return response
