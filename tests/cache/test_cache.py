"""A cache: values in and out, for a while."""

import math
from typing import cast

import pytest

from paceapi import Cache, MemoryStore
from paceapi.cache.namespace import Namespace
from paceapi.testing import FrozenClock

pytestmark = pytest.mark.anyio


def new_cache(**options: float) -> tuple[Cache, FrozenClock]:
    clock = FrozenClock()
    return Cache(clock=clock, ttl=options.get("ttl")), clock


async def test_a_value_that_was_set_is_got_back() -> None:
    cache, _ = new_cache()
    users = cache.namespace("user")
    await users.set("count", 3, ttl=60)
    assert await users.get("count") == 3


async def test_what_was_never_set_is_the_default() -> None:
    cache, _ = new_cache()
    users = cache.namespace("user")
    assert await users.get("count") is None
    assert await users.get("count", default=0) == 0


@pytest.mark.parametrize("value", [None, False, 0, "", [], {}])
async def test_a_value_that_is_nothing_much_is_still_a_value(value: object) -> None:
    cache, _ = new_cache()
    users = cache.namespace("user")
    await users.set("thing", value, ttl=60)
    assert await users.get("thing", default="missing") == value
    made: list[str] = []

    async def make() -> object:
        made.append("called")
        return "made"

    assert await users.get_or_set("thing", make, ttl=60) == value
    assert made == []


async def test_a_value_is_gone_when_its_time_is_up() -> None:
    cache, clock = new_cache()
    users = cache.namespace("user")
    await users.set("count", 3, ttl=60)
    clock.advance(59.9)
    assert await users.get("count") == 3
    clock.advance(0.1)
    assert await users.get("count") is None


async def test_setting_again_replaces_the_value_and_its_time() -> None:
    cache, clock = new_cache()
    users = cache.namespace("user")
    await users.set("count", 3, ttl=60)
    clock.advance(50)
    await users.set("count", 4, ttl=20)
    clock.advance(15)
    assert await users.get("count") == 4
    clock.advance(5)
    assert await users.get("count") is None


async def test_what_comes_back_is_a_copy() -> None:
    cache, _ = new_cache()
    users = cache.namespace("user")
    original = {"tags": ["a"]}
    await users.set("profile", original, ttl=60)
    original["tags"].append("changed after it was set")
    got = cast("dict[str, list[str]]", await users.get("profile"))
    assert got == {"tags": ["a"]}
    got["tags"].append("changed after it was got")
    assert await users.get("profile") == {"tags": ["a"]}


async def test_a_value_can_be_deleted_and_deleting_nothing_is_not_an_error() -> None:
    cache, _ = new_cache()
    users = cache.namespace("user")
    await users.set("count", 3, ttl=60)
    await users.delete("count")
    await users.delete("count")
    assert await users.get("count") is None


async def test_get_or_set_makes_the_value_once_and_then_serves_it() -> None:
    cache, clock = new_cache()
    users = cache.namespace("user")
    made: list[int] = []

    async def make() -> dict[str, int]:
        made.append(len(made))
        return {"loaded": len(made)}

    assert await users.get_or_set("profile", make, ttl=60) == {"loaded": 1}
    assert await users.get_or_set("profile", make, ttl=60) == {"loaded": 1}
    assert made == [0]
    clock.advance(60)
    assert await users.get_or_set("profile", make, ttl=60) == {"loaded": 2}


async def test_get_or_set_gives_the_same_thing_whether_it_made_it_or_found_it() -> None:
    # Until values are typed, they are kept as JSON, which has no tuples. What a caller
    # gets must not depend on whether the value happened to be in the cache.
    cache, _ = new_cache()
    users = cache.namespace("user")

    async def make() -> tuple[int, int]:
        return (1, 2)

    first = await users.get_or_set("pair", make, ttl=60)
    again = await users.get_or_set("pair", make, ttl=60)
    assert first == again == [1, 2]


async def test_a_factory_that_fails_caches_nothing_and_its_error_is_the_callers() -> None:
    cache, _ = new_cache()
    users = cache.namespace("user")

    async def broken() -> object:
        msg = "the database is away"
        raise ConnectionError(msg)

    with pytest.raises(ConnectionError, match="away"):
        await users.get_or_set("profile", broken, ttl=60)
    assert await users.get("profile", default="nothing") == "nothing"


# How long a value is kept


async def test_the_time_to_live_can_come_from_the_call_the_namespace_or_the_cache() -> None:
    cache, clock = new_cache(ttl=30)
    plain = cache.namespace("plain")
    longer = cache.namespace("longer", ttl=60)
    await plain.set("a", 1)
    await longer.set("a", 1)
    await longer.set("b", 1, ttl=10)
    clock.advance(10)
    assert (await plain.get("a"), await longer.get("a"), await longer.get("b")) == (1, 1, None)
    clock.advance(20)
    assert (await plain.get("a"), await longer.get("a")) == (None, 1)


async def test_with_no_time_to_live_anywhere_a_value_cannot_be_set() -> None:
    cache, _ = new_cache()
    users = cache.namespace("user")
    with pytest.raises(TypeError, match="how long to keep"):
        await users.set("count", 3)

    async def make() -> int:
        return 3

    with pytest.raises(TypeError, match="how long to keep"):
        await users.get_or_set("count", make)


@pytest.mark.parametrize("ttl", [0, -1, math.inf, math.nan])
async def test_a_time_to_live_is_more_than_nothing_and_not_for_ever(ttl: float) -> None:
    cache, _ = new_cache()
    with pytest.raises(ValueError, match="ttl must be"):
        await cache.namespace("user").set("count", 3, ttl=ttl)
    with pytest.raises(ValueError, match="ttl must be"):
        cache.namespace("user", ttl=ttl)
    with pytest.raises(ValueError, match="ttl must be"):
        Cache(ttl=ttl)


@pytest.mark.parametrize("ttl", ["60", True, None])
async def test_a_time_to_live_is_a_number(ttl: object) -> None:
    cache, _ = new_cache()
    users = cache.namespace("user")
    if ttl is None:
        return
    with pytest.raises(TypeError, match="ttl must be a number"):
        await users.set("count", 3, ttl=cast("float", ttl))


# What can be kept, until values are typed


@pytest.mark.parametrize("value", [object(), {1, 2}, b"bytes", math.nan, math.inf])
async def test_a_value_that_json_cannot_write_is_refused(value: object) -> None:
    cache, _ = new_cache()
    users = cache.namespace("user")
    with pytest.raises(TypeError, match="cannot be kept as JSON"):
        await users.set("thing", value, ttl=60)
    assert await users.get("thing", default="nothing") == "nothing"


# The cache itself


async def test_a_cache_needs_nothing_to_be_made() -> None:
    users = Cache().namespace("user")
    await users.set("count", 3, ttl=60)
    assert await users.get("count") == 3
    assert isinstance(users, Namespace)


async def test_two_caches_on_one_store_keep_out_of_each_others_way() -> None:
    store, clock = MemoryStore(), FrozenClock()
    one = Cache(store, clock=clock, prefix="one").namespace("user")
    other = Cache(store, clock=clock, prefix="other").namespace("user")
    await one.set("count", 1, ttl=60)
    assert await other.get("count") is None
    await other.set("count", 2, ttl=60)
    assert (await one.get("count"), await other.get("count")) == (1, 2)


def test_mistakes_in_making_a_cache_are_refused_at_once() -> None:
    with pytest.raises(TypeError, match="store must be an instance"):
        Cache(cast("MemoryStore", MemoryStore))
    with pytest.raises(ValueError, match="prefix must not be empty"):
        Cache(prefix=" ")
    with pytest.raises(TypeError, match="prefix must be text"):
        Cache(prefix=cast("str", 7))


async def test_deleting_one_value_leaves_everything_else_of_its_entity() -> None:
    cache, _ = new_cache(ttl=60)
    ada = cache.namespace("user").entity(1)
    await ada.set("profile", "kept")
    await ada.set("settings", "kept")
    await cache.namespace("user").set("defaults", "kept")
    await ada.delete("profile")
    assert await ada.get("profile") is None
    assert await ada.get("settings") == "kept"
    assert await cache.namespace("user").get("defaults") == "kept"
