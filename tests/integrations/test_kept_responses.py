"""Which built responses are kept, and with which of their headers."""

import pytest
from starlette.responses import Response

from paceapi.integrations._kept_responses import built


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
    assert kept is not None
    names = [each for each, _ in kept.headers]
    assert name.lower() not in names
    assert "x-kept" in names


def test_a_body_that_is_a_view_of_bytes_is_kept_as_the_bytes() -> None:
    class Viewed(Response):
        def render(self, content: object) -> bytes | memoryview:
            return memoryview(b"seen through")

    kept = built(Viewed(None), for_one=False, varying=())
    assert kept is not None
    assert kept.payload == b"seen through"
    assert isinstance(kept.payload, bytes)


def test_its_own_etag_is_its_validator_and_is_not_kept_twice() -> None:
    kept = built(Response(b"hello", headers={"ETag": 'W/"mine"'}), for_one=False, varying=())
    assert kept is not None
    assert kept.etag == 'W/"mine"'
    assert "etag" not in [each for each, _ in kept.headers]
