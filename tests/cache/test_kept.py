"""A response as a cache keeps it: what was returned, and what it was sent with."""

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import BaseModel

from paceapi.cache._http import etag
from paceapi.cache._kept import Kept, KeptResponses
from paceapi.cache._values import Codec
from paceapi.cache.serializers import JSONSerializer, PickleSerializer


class Profile(BaseModel):
    id: int
    name: str = "Ada"


def a_value(value: object, payload: bytes) -> Kept:
    """What an endpoint returned, kept as a route keeps it: with a weak tag of its bytes."""
    return Kept(0, (), etag(payload, weak=True), payload, value)


def test_a_returned_value_is_kept_as_its_serializer_writes_it() -> None:
    inner = JSONSerializer()
    responses = KeptResponses(inner)
    kept = a_value(Profile(id=1), inner.dumps(Profile(id=1), Profile))
    assert kept.payload == b'{"id":1,"name":"Ada"}'
    assert kept.etag.startswith('W/"')  # weak: the body is serialised again for each response
    assert (kept.status, kept.headers, kept.built) == (0, (), False)
    written = responses.dumps(kept, Profile)
    assert written.endswith(b'\n{"id":1,"name":"Ada"}')
    back = responses.loads(written, Profile)
    assert back == kept
    assert isinstance(back.value, Profile)  # read back as its type


def test_two_values_that_are_written_alike_have_one_etag() -> None:
    inner = JSONSerializer()
    one = a_value(Profile(id=1), inner.dumps(Profile(id=1), Profile))
    same = a_value(Profile(id=1), inner.dumps(Profile(id=1), Profile))
    other = a_value(Profile(id=2), inner.dumps(Profile(id=2), Profile))
    assert one.etag == same.etag
    assert one.etag != other.etag


@given(body=st.binary(max_size=200))
def test_a_built_response_keeps_its_bytes_whatever_they_are(body: bytes) -> None:
    # Not text, and with line ends in it: an image, or a body that was compressed.
    responses = KeptResponses(JSONSerializer())
    headers = (("content-type", "image/png"), ("x-made-by", "é"))
    kept = Kept(201, headers, '"its-own"', body, built=True)
    back = responses.loads(responses.dumps(kept, None), None)
    assert back == kept
    assert back.payload == body
    assert back.value is None


def test_a_response_is_not_read_as_a_plain_value_nor_a_plain_value_as_a_response() -> None:
    inner = JSONSerializer()
    plain, responses = Codec(inner, Profile, 1), Codec(KeptResponses(inner), Profile, 1)
    kept = a_value(Profile(id=1), inner.dumps(Profile(id=1), Profile))
    assert responses.unpack(responses.pack(kept)) == kept
    with pytest.raises(ValueError, match="another stamp"):
        plain.unpack(responses.pack(kept))
    with pytest.raises(ValueError, match="another stamp"):
        responses.unpack(plain.pack(Profile(id=1)))


def test_it_is_named_after_the_serializer_it_is_over_and_follows_its_fingerprints() -> None:
    json, pickled = KeptResponses(JSONSerializer()), KeptResponses(PickleSerializer())
    assert json.name == "response:json"
    assert pickled.name == "response:pickle"
    assert json.fingerprint(Profile) == JSONSerializer().fingerprint(Profile)
    assert json.fingerprint(None) == JSONSerializer().fingerprint(None)


def test_only_a_kept_response_is_written() -> None:
    with pytest.raises(TypeError, match="a kept response, not a Profile"):
        KeptResponses(JSONSerializer()).dumps(Profile(id=1), Profile)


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
        b'[200, [], "e", false]\nnot a profile',
    ],
)
def test_what_is_not_a_kept_response_cannot_be_read_as_one(data: bytes) -> None:
    with pytest.raises(ValueError):  # noqa: PT011 - whatever kind: it is a miss
        KeptResponses(JSONSerializer()).loads(data, Profile)
