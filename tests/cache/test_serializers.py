"""How a cache writes its values: a stamp of what wrote them, and any serializer."""

import dataclasses
import logging
import sys
import types

import pytest

from paceapi import Cache, MemoryStore
from paceapi.cache.serializers import JSONSerializer, PickleSerializer, Serializer
from paceapi.observe import CacheErrorEvent, CacheEvent
from paceapi.testing import FrozenClock

pytestmark = pytest.mark.anyio


async def kept(store: MemoryStore, key: str, clock: FrozenClock) -> bytes:
    """What the store holds under a key, as it is."""
    entry, _ = await store.read(key, [], now=clock.now())
    assert entry is not None
    return entry.value


async def test_a_value_is_kept_behind_a_stamp_of_what_wrote_it() -> None:
    store, clock = MemoryStore(), FrozenClock()
    cache = Cache(store, clock=clock, ttl=60)
    await cache.namespace("n").set("a", {"x": 1})
    assert await kept(store, "pace:c:{n:-:a}", clock) == b'["json","-",1]\n{"x":1}'


async def test_a_value_under_another_schema_number_is_a_miss() -> None:
    cache = Cache(ttl=60)
    first, second = cache.namespace("n"), cache.namespace("n", schema=2)
    await first.set("a", "old meaning")
    assert await second.get("a") is None
    await first.entity(7).set("a", "old meaning")
    assert await second.entity(7).get("a") is None  # a scope keeps its namespace's number
    assert await first.entity(7).get("a") == "old meaning"
    await second.set("a", "new meaning")
    assert await second.get("a") == "new meaning"
    assert await first.get("a") is None


async def test_a_value_another_serializer_wrote_is_a_miss() -> None:
    store = MemoryStore()
    as_json, as_pickle = Cache(store, ttl=60), Cache(store, ttl=60, serializer=PickleSerializer())
    await as_json.namespace("n").set("a", [1, 2])
    assert await as_pickle.namespace("n").get("a") is None
    await as_pickle.namespace("n").set("a", (1, 2))
    assert await as_pickle.namespace("n").get("a") == (1, 2)
    assert await as_json.namespace("n").get("a") is None


@dataclasses.dataclass
class Point:
    x: int
    y: int


@pytest.mark.parametrize("value", [(1, "a"), {1, 2}, Point(1, 2), {1: (2, 3)}, None, 1.5])
async def test_pickle_gives_back_exactly_what_was_kept(value: object) -> None:
    things = Cache(ttl=60, serializer=PickleSerializer()).namespace("thing")
    await things.set("it", value)
    got = await things.get("it", default="missing")
    assert got == value
    assert type(got) is type(value)


async def test_pickle_refuses_what_cannot_be_pickled() -> None:
    things = Cache(ttl=60, serializer=PickleSerializer()).namespace("thing")
    with pytest.raises(TypeError, match="A function cannot be pickled"):
        await things.set("it", lambda: None)
    assert await things.get("it") is None


class PassingItselfOff:
    """A serializer that takes another's name, and writes what the other cannot read."""

    def __init__(self, name: str) -> None:
        self.name = name

    def fingerprint(self, kind: type[object] | None) -> str:
        return "-"

    def dumps(self, value: object, kind: type[object] | None) -> bytes:
        return b"\x00 neither JSON nor a pickle"

    def loads(self, data: bytes, kind: type[object] | None) -> object:
        raise AssertionError


@pytest.mark.parametrize("real", [JSONSerializer(), PickleSerializer()], ids=["json", "pickle"])
async def test_bytes_under_the_right_stamp_that_cannot_be_read_are_a_miss(real: Serializer) -> None:
    store = MemoryStore()
    await Cache(store, ttl=60, serializer=PassingItselfOff(real.name)).namespace("n").set("a", 1)
    assert (
        await Cache(store, ttl=60, serializer=real).namespace("n").get("a", "missing") == "missing"
    )


async def test_a_pickle_of_a_class_that_has_gone_is_a_miss(
    caplog: pytest.LogCaptureFixture,
) -> None:
    module = types.ModuleType("gone_tomorrow")
    sys.modules["gone_tomorrow"] = module
    try:
        exec("class Thing:\n    pass\n", module.__dict__)  # noqa: S102 - a class to take away again
        things = Cache(ttl=60, serializer=PickleSerializer()).namespace("thing")
        await things.set("it", module.Thing())
        assert type(await things.get("it")).__name__ == "Thing"
        module.__dict__.pop("Thing")
        with caplog.at_level(logging.INFO, logger="paceapi"):
            assert await things.get("it", default="missing") == "missing"
        assert caplog.records == []  # what a deploy does every day, and no failure
    finally:
        del sys.modules["gone_tomorrow"]


class Backwards:
    """A serializer written against nothing but the protocol's shape: text, kept backwards."""

    name = "backwards"

    def fingerprint(self, kind: type[object] | None) -> str:
        return "-"

    def dumps(self, value: object, kind: type[object] | None) -> bytes:
        if not isinstance(value, str):
            msg = "only text"
            raise TypeError(msg)
        return value[::-1].encode()

    def loads(self, data: bytes, kind: type[object] | None) -> object:
        return data.decode()[::-1]


def as_serializer(serializer: Serializer) -> Serializer:
    return serializer


async def test_a_serializer_of_ones_own_is_used() -> None:
    store, clock = MemoryStore(), FrozenClock()
    words = Cache(store, clock=clock, ttl=60, serializer=as_serializer(Backwards())).namespace("w")
    await words.set("a", "stressed")
    assert await kept(store, "pace:c:{w:-:a}", clock) == b'["backwards","-",1]\ndesserts'
    assert await words.get("a") == "stressed"
    with pytest.raises(TypeError, match="only text"):
        await words.set("a", 5)


async def make_a_tuple() -> object:
    return (3, 4)


async def test_a_namespace_can_have_a_serializer_of_its_own() -> None:
    cache = Cache(ttl=60)
    plain, pickled = (
        cache.namespace("plain"),
        cache.namespace("blob", serializer=PickleSerializer()),
    )
    await plain.set("a", (1, 2))
    await pickled.set("a", (1, 2))
    assert await plain.get("a") == [1, 2]
    assert await pickled.get("a") == (1, 2)
    assert await pickled.entity(7).get_or_set("b", make_a_tuple) == (3, 4)
    assert await pickled.entity(7).get("b") == (3, 4)


def test_a_serializer_has_to_be_an_instance_that_can_serialize() -> None:
    with pytest.raises(TypeError, match=r"write PickleSerializer\(\)"):
        Cache(serializer=PickleSerializer)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError, match=r"write JSONSerializer\(\)"):
        Cache().namespace("n", serializer=JSONSerializer)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError) as refused:
        Cache(serializer="json")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    assert str(refused.value) == (
        "str cannot write a cache's values: it has no name, fingerprint, dumps or loads. "
        "A serializer has name, fingerprint, dumps and loads, as JSONSerializer has."
    )


@pytest.mark.parametrize("schema", [True, 1.0, "2", None])
def test_a_schema_number_must_be_a_whole_number(schema: object) -> None:
    with pytest.raises(TypeError, match="schema must be a whole number"):
        Cache().namespace("n", schema=schema)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


async def test_json_says_what_it_cannot_keep_and_why() -> None:
    things = Cache(ttl=60).namespace("thing")
    with pytest.raises(TypeError, match="cannot be kept as JSON"):
        await things.set("it", float("nan"))
    with pytest.raises(TypeError, match="cannot be kept as JSON"):
        await things.get_or_set("it", make_a_point)
    assert await things.get("it") is None


async def make_a_point() -> object:
    return Point(1, 2)


def test_the_serializers_say_what_they_are() -> None:
    assert JSONSerializer().name == "json"
    assert PickleSerializer().name == "pickle"
    assert JSONSerializer().fingerprint(None) == "-"
    assert PickleSerializer().fingerprint(Point) == "-"


class Breaking:
    """A serializer whose reading fails in a way of its own, as one that unpacks bytes may."""

    name = "breaking"

    def fingerprint(self, kind: type[object] | None) -> str:
        return "-"

    def dumps(self, value: object, kind: type[object] | None) -> bytes:
        return b"cut short"

    def loads(self, data: bytes, kind: type[object] | None) -> object:
        msg = "incomplete or truncated stream"
        raise EOFError(msg)


class Listening:
    def __init__(self) -> None:
        self.outcomes: list[str] = []
        self.errors: list[CacheErrorEvent] = []

    def on_cache(self, event: CacheEvent) -> None:
        self.outcomes.append(event.outcome)

    def on_cache_error(self, event: CacheErrorEvent) -> None:
        self.errors.append(event)


async def test_a_value_that_cannot_be_read_for_any_reason_is_a_miss_and_is_told(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # One damaged value must not make every read of it an error until its time is up.
    listening = Listening()
    things = Cache(ttl=60, serializer=Breaking(), observers=[listening]).namespace("thing")
    await things.set("it", "whole")
    with caplog.at_level(logging.INFO, logger="paceapi"):
        assert await things.get("it", "missing") == "missing"
    assert [record.levelname for record in caplog.records] == ["WARNING"]  # a miss, as any is
    assert "The cache's serializer failed on get." in caplog.records[0].getMessage()
    assert listening.outcomes == ["set", "miss"]
    (told,) = listening.errors
    assert (told.namespace, told.resource, told.operation) == ("thing", "it", "get")
    assert told.source == "serializer"  # the store gave the bytes: it is not what failed
    assert isinstance(told.error, EOFError)

    async def make() -> object:
        return "made"

    with pytest.raises(EOFError):  # reading back what it has just written: a broken serializer
        await things.get_or_set("it", make)


async def test_json_nested_too_deeply_to_read_is_a_miss() -> None:
    store = MemoryStore()
    await Cache(store, ttl=60, serializer=Deep()).namespace("n").set("a", 1)
    assert await Cache(store, ttl=60).namespace("n").get("a", "missing") == "missing"


class Deep(PassingItselfOff):
    """Writes, under JSON's name, lists inside lists further down than Python will follow."""

    def __init__(self) -> None:
        super().__init__("json")

    def dumps(self, value: object, kind: type[object] | None) -> bytes:
        return b"[" * 200_000 + b"]" * 200_000


async def test_a_refusal_by_json_does_not_carry_what_json_said_about_the_value() -> None:
    things = Cache(ttl=60).namespace("thing")
    with pytest.raises(TypeError) as refused:
        await things.set("it", {"s3cret-key": Login("ada", "s3cret")})
    # From Python 3.14, json's own error notes which dictionary key it was at.
    assert refused.value.__cause__ is None
    assert refused.value.__suppress_context__


# Carried from the review of the cache core


@dataclasses.dataclass
class Login:
    user: str
    password: str


async def test_a_value_that_is_refused_is_named_by_its_type_and_not_shown() -> None:
    things = Cache(ttl=60).namespace("thing")
    with pytest.raises(TypeError) as refused:
        await things.set("it", {"login": Login("ada", "s3cret")})
    assert "Login" in str(refused.value)
    assert "s3cret" not in str(refused.value)


def test_a_time_to_live_too_large_to_be_a_number_of_seconds_is_refused_like_any_other() -> None:
    with pytest.raises(ValueError, match="ttl must be more than zero and finite"):
        Cache(ttl=10**400)
