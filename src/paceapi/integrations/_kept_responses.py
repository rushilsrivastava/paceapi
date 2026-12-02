"""Which responses are kept, as what, and how a kept one is sent again."""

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
        "server",
        "transfer-encoding",
    }
)
"""Headers that belong to one sending of a response, or are written again each time."""

_PARTIAL: Final = 206


def headers_of(response: Response | None) -> list[tuple[str, str]]:
    """A response's headers as they stand, names in lower case."""
    if response is None:
        return []
    return [
        (name.decode("latin-1").lower(), value.decode("latin-1"))
        for name, value in response.raw_headers
    ]


def may_be_kept(status: int, headers: Headers, *, for_one: bool) -> bool:
    """Whether a response is one to keep.

    Not one that did not succeed, or is part of something. Not one that
    sets a cookie: kept, it would hand one caller's cookie to the next.
    Not one whose endpoint says `no-store`, nor one it says is `private`
    unless it is kept for one entity or the route itself says the same.

    Args:
        status: Its status code.
        headers: Its headers.
        for_one: Whether what is kept is kept apart for whoever it was
            made for.
    """
    if not 200 <= status < 300 or status == _PARTIAL:  # noqa: PLR2004 - the 2xx statuses
        return False
    if any(name == "set-cookie" for name, _ in headers):
        return False
    said = directives([value for name, value in headers if name == "cache-control"])
    return "no-store" not in said and (for_one or "private" not in said)


def built(response: Response, *, for_one: bool) -> Kept | None:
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
        or not may_be_kept(response.status_code, headers, for_one=for_one)
    ):
        return None
    own = next((value for name, value in headers if name == "etag"), None)
    lasting = tuple(pair for pair in headers if pair[0] not in _NOT_KEPT)
    data = bytes(cast("Buffer", body))
    return Kept(response.status_code, lasting, own or etag(data, weak=False), data, built=True)


def rebuilt(status: int, body: bytes, kept: Headers, ours: Headers) -> Response:
    """Build a response from what was kept, with this sending's own headers over it."""
    response = Response(body, status)
    for name, value in kept:
        response.headers.append(name, value)
    put(response, ours)
    return response


def put(response: Response, headers: Headers) -> None:
    """Put headers on a response, in place of any it has of the same names."""
    for name, value in headers:
        response.headers[name] = value
