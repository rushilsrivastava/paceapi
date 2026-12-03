"""Namespaces, entities and resources: what keeps one cached value apart from another."""

import uuid
from typing import cast

import pytest

from paceapi import Cache, MemoryStore
from paceapi.testing import FrozenClock

pytestmark = pytest.mark.anyio


def new_cache() -> Cache:
    return Cache(clock=FrozenClock(), ttl=60)


async def test_each_namespace_keeps_its_own_values() -> None:
    cache = new_cache()
    await cache.namespace("user").set("count", 1)
    await cache.namespace("team").set("count", 2)
    assert await cache.namespace("user").get("count") == 1
    assert await cache.namespace("team").get("count") == 2


async def test_each_resource_keeps_its_own_value() -> None:
    users = new_cache().namespace("user")
    await users.set("profile", "a")
    await users.set("settings", "b")
    assert (await users.get("profile"), await users.get("settings")) == ("a", "b")


async def test_each_entity_keeps_its_own_values() -> None:
    users = new_cache().namespace("user")
    await users.entity(42).set("profile", "ada")
    await users.entity(43).set("profile", "grace")
    assert await users.entity(42).get("profile") == "ada"
    assert await users.entity(43).get("profile") == "grace"


async def test_a_namespace_and_its_entities_are_apart() -> None:
    users = new_cache().namespace("user")
    await users.set("profile", "everyone's")
    await users.entity(42).set("profile", "ada's")
    assert await users.get("profile") == "everyone's"
    assert await users.entity(42).get("profile") == "ada's"


async def test_the_same_handle_made_twice_is_the_same_place() -> None:
    cache = new_cache()
    await cache.namespace("user").entity(42).set("profile", "ada")
    assert await cache.namespace("user").entity("42").get("profile") == "ada"


@pytest.mark.parametrize(
    ("one", "other"),
    [
        (("user", "42", "a:b"), ("user", "42:a", "b")),
        (("user:42", None, "a"), ("user", "42", "a")),
        (("user", "-", "a"), ("user", None, "a")),
        (("user", "e=1", "a"), ("user", "1", "a")),
        (("user", "a%3Ab", "c"), ("user", "a:b", "c")),
        (("user", "1", "a"), ("users", "1", "a")),
        (("a" * 200, None, "x"), ("a" * 201, None, "x")),
    ],
)
async def test_names_that_look_alike_once_joined_are_still_apart(
    one: tuple[str, str | None, str], other: tuple[str, str | None, str]
) -> None:
    cache = new_cache()

    async def put(where: tuple[str, str | None, str], value: str) -> None:
        namespace, entity, resource = where
        handle = cache.namespace(namespace)
        await (handle if entity is None else handle.entity(entity)).set(resource, value)

    async def got(where: tuple[str, str | None, str]) -> object:
        namespace, entity, resource = where
        handle = cache.namespace(namespace)
        return await (handle if entity is None else handle.entity(entity)).get(resource)

    await put(one, "one")
    await put(other, "other")
    assert (await got(one), await got(other)) == ("one", "other")


async def test_a_scope_keeps_its_namespaces_time_to_live() -> None:
    clock = FrozenClock()
    users = Cache(clock=clock).namespace("user", ttl=30)
    await users.entity(42).set("profile", "ada")
    clock.advance(29)
    assert await users.entity(42).get("profile") == "ada"
    clock.advance(1)
    assert await users.entity(42).get("profile") is None


def test_mistakes_in_names_are_refused_when_they_are_made() -> None:
    cache = new_cache()
    with pytest.raises(ValueError, match="namespace must not be empty"):
        cache.namespace("  ")
    with pytest.raises(TypeError, match="namespace must be text"):
        cache.namespace(cast("str", 7))
    users = cache.namespace("user")
    with pytest.raises(TypeError, match="entity must be text, a whole number or a UUID"):
        users.entity(cast("int", 4.2))
    with pytest.raises(TypeError, match="entity must be text, a whole number or a UUID"):
        users.entity(cast("int", True))  # noqa: FBT003 - the mistake under test
    with pytest.raises(ValueError, match="entity must not be empty"):
        users.entity("")
    with pytest.raises(TypeError, match="already has an entity"):
        users.entity(42).entity(7)


async def test_a_resource_has_to_be_named() -> None:
    users = new_cache().namespace("user")
    with pytest.raises(ValueError, match="resource must not be empty"):
        await users.get("")
    with pytest.raises(TypeError, match="resource must be text"):
        await users.set(cast("str", 5), "value")


def test_a_handle_says_where_it_points() -> None:
    cache = new_cache()
    assert repr(cache.namespace("user")) == "Namespace('user')"
    assert repr(cache.namespace("user").entity(42)) == "Namespace('user', entity='42')"


async def test_the_names_in_the_store_are_readable_and_stay_as_they_are() -> None:
    # Another process, or an older version, may be reading what this one wrote.
    store, clock = MemoryStore(), FrozenClock()
    cache = Cache(store, clock=clock, ttl=60, prefix="shop")
    await cache.namespace("user").set("count", 1)
    await cache.namespace("user").entity(42).set("profile", "ada")
    now = clock.now()
    plain, _ = await store.read("shop:c:{user:-:count}", [], now=now)
    scoped, _ = await store.read("shop:c:{user:e=42}:profile", [], now=now)
    assert (plain is not None, scoped is not None) == (True, True)
    _, tokens = await store.read(
        "shop:c:{user:e=42}:profile",
        ["shop:t", "shop:t:user", "shop:t:{user:e=42}", "shop:t:{user:e=42}:profile"],
        now=now,
    )
    assert scoped is not None
    assert scoped.tokens == tokens
    _, tokens = await store.read(
        "shop:c:{user:-:count}", ["shop:t", "shop:t:user", "shop:t:{user:-:count}"], now=now
    )
    assert plain is not None
    assert plain.tokens == tokens


async def test_something_in_the_store_that_this_cache_did_not_write_is_as_good_as_nothing() -> None:
    store, clock = MemoryStore(), FrozenClock()
    users = Cache(store, clock=clock, ttl=60).namespace("user")
    await users.set("count", 1)
    tokens = ["pace:t", "pace:t:user", "pace:t:{user:-:count}"]
    await store.write(
        "pace:c:{user:-:count}", b"\xff not json", tokens=tokens, seen=None, ttl=60, now=clock.now()
    )
    assert await users.get("count", default="nothing") == "nothing"

    async def make() -> int:
        return 2

    assert await users.get_or_set("count", make) == 2


async def test_a_uuid_is_a_scope_as_text_and_a_whole_number_are() -> None:
    # What most apps name a user or a tenant by. As a function's argument it was
    # refused on the first call, which is a 500 for whoever made it.
    cache = Cache(ttl=60)
    users = cache.namespace("user")
    who = uuid.UUID("12345678-1234-5678-1234-567812345678")
    await users.entity(who).set("profile", "Ada")
    assert await users.entity(who).get("profile") == "Ada"
    # The same one written as text is the same scope.
    assert await users.entity(str(who)).get("profile") == "Ada"

    loads: list[uuid.UUID] = []

    @users.cached("plan", entity="user_id")
    async def plan(user_id: uuid.UUID) -> str:
        loads.append(user_id)
        return "free"

    assert [await plan(who), await plan(who)] == ["free", "free"]
    assert loads == [who]
    await users.entity(who).invalidate()
    assert await plan(who) == "free"
    assert loads == [who, who]
