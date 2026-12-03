"""Which built responses are kept, and with which of their headers."""

import pytest
from starlette.background import BackgroundTask
from starlette.responses import Response, StreamingResponse

from paceapi.cache._kept import Kept
from paceapi.integrations._kept_responses import built
from paceapi.integrations._unkept import Refused


@pytest.mark.parametrize(
    "name",
    [
        "Age",
        "Cache-Status",
        "Connection",
        "Content-Length",
        "Date",
        "Keep-Alive",
        "Server",
        "Transfer-Encoding",
        # What a rate limit says of the request it counted, and of no other.
        "Retry-After",
        "X-RateLimit-Limit",
        "X-RateLimit-Remaining",
        "X-RateLimit-Reset",
        "RateLimit",
        "RateLimit-Policy",
        "RateLimit-Remaining",
    ],
)
def test_what_belongs_to_one_sending_of_a_response_is_not_kept_with_it(name: str) -> None:
    response = Response(b"hello", headers={name: "1", "X-Kept": "yes"})
    kept = built(response, for_one=False, varying=())
    assert isinstance(kept, Kept)
    names = [each for each, _ in kept.headers]
    assert name.lower() not in names
    assert "x-kept" in names


def test_a_body_that_is_a_view_of_bytes_is_kept_as_the_bytes() -> None:
    class Viewed(Response):
        def render(self, content: object) -> bytes | memoryview:
            return memoryview(b"seen through")

    kept = built(Viewed(None), for_one=False, varying=())
    assert isinstance(kept, Kept)
    assert kept.payload == b"seen through"
    assert isinstance(kept.payload, bytes)


def test_its_own_etag_is_its_validator_and_is_not_kept_twice() -> None:
    kept = built(Response(b"hello", headers={"ETag": 'W/"mine"'}), for_one=False, varying=())
    assert isinstance(kept, Kept)
    assert kept.etag == 'W/"mine"'
    assert "etag" not in [each for each, _ in kept.headers]


@pytest.mark.parametrize(
    ("status", "headers", "why"),
    [
        (404, {}, Refused("status")),
        (206, {}, Refused("status")),
        (200, {"Cache-Control": "private"}, Refused("said")),
        # What it says of itself comes first: nothing else is the route's to fix then.
        (200, {"Cache-Control": "no-store", "Set-Cookie": "a=b"}, Refused("said")),
        (200, {"Vary": "X-Mine, *"}, Refused("said")),
        (200, {"Set-Cookie": "a=b", "Vary": "X-Mine"}, Refused("cookie")),
        (200, {"Vary": "Accept, X-Mine, X-Other"}, Refused("vary", "x-mine")),
    ],
)
def test_a_response_that_is_not_kept_comes_with_why(
    status: int, headers: dict[str, str], why: Refused
) -> None:
    response = Response(b"hello", status, headers)
    assert built(response, for_one=False, varying=("Accept",)) == why
    # Whether its body could be kept is not looked at until the rest of it can.
    streamed = StreamingResponse(iter([b"hello"]), status, headers)
    assert built(streamed, for_one=False, varying=("Accept",)) == why


def test_a_response_with_nothing_to_keep_or_more_to_do_comes_with_why() -> None:
    streamed = StreamingResponse(iter([b"hello"]))
    assert built(streamed, for_one=False, varying=()) == Refused("body")
    busy = Response(b"hello", background=BackgroundTask(print))
    assert built(busy, for_one=False, varying=()) == Refused("background")
