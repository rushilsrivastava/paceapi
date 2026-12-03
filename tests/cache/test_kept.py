"""A response as a cache keeps it: its body, and what it was sent with."""

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import BaseModel

from paceapi.cache._kept import Kept, KeptResponses
from paceapi.cache._values import Codec
from paceapi.cache.serializers import JSONSerializer


class Profile(BaseModel):
    id: int
    name: str = "Ada"


@given(body=st.binary(max_size=200), built=st.booleans())
def test_a_response_keeps_its_bytes_whatever_they_are(body: bytes, built: bool) -> None:  # noqa: FBT001 - whoever built it
    # Not text, and with line ends in it: an image, or a body that was compressed.
    responses = KeptResponses()
    headers = (("content-type", "image/png"), ("x-made-by", "é"))
    kept = Kept(201, headers, '"its-own"', body, built=built)
    written = responses.dumps(kept, None)
    assert written.endswith(b"\n" + body)
    back = responses.loads(written, None)
    assert back == kept
    assert back.payload == body
    assert back.built is built


def test_a_response_is_not_read_as_a_plain_value_nor_a_plain_value_as_a_response() -> None:
    plain, responses = Codec(JSONSerializer(), None, 1), Codec(KeptResponses(), None, 1)
    kept = Kept(200, (), '"tag"', b'{"id":1}')
    assert responses.unpack(responses.pack(kept)) == kept
    with pytest.raises(ValueError, match="another stamp"):
        plain.unpack(responses.pack(kept))
    with pytest.raises(ValueError, match="another stamp"):
        responses.unpack(plain.pack({"id": 1}))


def test_what_was_kept_as_a_returned_value_is_never_read_as_a_body() -> None:
    # Before a response was kept as its bytes, what an endpoint returned was kept as the
    # namespace's serializer wrote it, under that serializer's name. Sent as a body, it
    # would be the value without its aliases and with what the route leaves out.
    before = b'["response:json","-",1]\n[0,[],"W/\\"tag\\"",false]\n{"id":1,"internal":"secret"}'
    with pytest.raises(ValueError, match="another stamp"):
        Codec(KeptResponses(), None, 1).unpack(before)


def test_it_has_one_name_and_one_fingerprint_whatever_the_route_returns() -> None:
    responses = KeptResponses()
    assert responses.name == "response"
    assert responses.fingerprint(None) == responses.fingerprint(Profile) == "-"


def test_only_a_kept_response_is_written() -> None:
    with pytest.raises(TypeError, match="a kept response, not a Profile"):
        KeptResponses().dumps(Profile(id=1), Profile)


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"no line end at all",
        b'[200,[],"e",true]',
        b"not json\nbody",
        b'{"a": 1}\nbody',
        b"[200]\nbody",
        b'[200, [["a"]], "e", true]\nbody',
        b'["200", [], "e", true]\nbody',
        b"[200, [], 5, true]\nbody",
        b'[200, [], "e", "yes"]\nbody',
        b'[200, [["a", 1]], "e", true]\nbody',
    ],
)
def test_what_is_not_a_kept_response_cannot_be_read_as_one(data: bytes) -> None:
    with pytest.raises(ValueError):  # noqa: PT011 - whatever kind: it is a miss
        KeptResponses().loads(data, None)
