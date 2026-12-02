"""Which responses are kept, as what, and how a kept one is built again."""

from collections.abc import Buffer, Sequence
from typing import Final, cast

from starlette.responses import Response

from paceapi.cache._http import directives, etag
from paceapi.cache._kept import Kept

type Headers = Sequence[tuple[str, str]]
"""A response's headers, names in lower case."""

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


def lasting(headers: Headers) -> tuple[tuple[str, str], ...]:
    """The headers that are kept with a response and sent with it again."""
    return tuple(
        (name, value)
        for name, value in headers
        if name not in _NOT_KEPT and not name.startswith(_OF_A_LIMIT)
    )


def without_a_body(headers: Headers) -> list[tuple[str, str]]:
    """The headers that go with a response that says "you have it", which has no body."""
    return [(name, value) for name, value in headers if name not in _OF_THE_BODY]


def may_be_kept(status: int, headers: Headers, *, for_one: bool, varying: Sequence[str]) -> bool:
    """Whether a response is one to keep.

    Not one that did not succeed, or is part of something. Not one that
    sets a cookie: kept, it would hand one caller's cookie to the next.
    Not one that says `no-store`, or `no-cache`, which is "ask me before
    this is used again"; nor one that says it is `private`, unless it is
    kept for one entity. And not one that depends on a request header the
    route did not declare: kept, it would be sent to a request it was
    not made for.

    Args:
        status: Its status code.
        headers: Its headers.
        for_one: Whether what is kept is kept apart for one entity.
        varying: The request headers the route says its responses depend on.
    """
    if not 200 <= status < 300 or status == _PARTIAL:  # noqa: PLR2004 - the 2xx statuses
        return False
    if all_of(headers, "set-cookie"):
        return False
    said = directives(all_of(headers, "cache-control"))
    if "no-store" in said or "no-cache" in said or ("private" in said and not for_one):
        return False
    declared = {name.lower() for name in varying}
    depends_on = [
        name.strip().lower() for line in all_of(headers, "vary") for name in line.split(",")
    ]
    return all(name in declared for name in depends_on if name)


def built(response: Response, *, for_one: bool, varying: Sequence[str]) -> Kept | None:
    """Keep a response the endpoint built itself, if it is one to keep.

    One whose body is in memory, and which has nothing to do after it is
    sent: a streamed response is passed on as it is, and so is one with a
    background task, which would not run when the response is sent again.
    """
    body: object = getattr(response, "body", None)
    headers = headers_of(response)
    if (
        not isinstance(body, (bytes, memoryview))
        or response.background is not None
        or not may_be_kept(response.status_code, headers, for_one=for_one, varying=varying)
    ):
        return None
    own = all_of(headers, "etag")
    data = bytes(cast("Buffer", body))
    tag = own[0] if own else etag(data, weak=False)
    return Kept(response.status_code, lasting(headers), tag, data, built=True)


def rebuilt(status: int, body: bytes, headers: Headers) -> Response:
    """Build a response from a status, a body and the headers kept with them."""
    response = Response(body, status)
    for name, value in headers:
        response.headers.append(name, value)
    return response
