"""Invalidating a cache at any level, and clearing out what is left behind."""

from collections.abc import Awaitable, Callable, Sequence
from typing import cast

import pytest

from paceapi import Cache, MemoryStore
from paceapi.cache.namespace import Namespace
from paceapi.stores.caching import Entry
from paceapi.testing import FrozenClock

pytestmark = pytest.mark.anyio

EVERYWHERE = [
    ("user", None, "defaults"),
    ("user", "1", "profile"),
    ("user", "1", "settings"),
    ("user", "2", "profile"),
    ("team", "1", "profile"),
]


def handle(cache: Cache, namespace: str, entity: str | None) -> Namespace:
    found = cache.namespace(namespace)
    return found if entity is None else found.scope(entity)


async def filled() -> Cache:
    cache = Cache(clock=FrozenClock(), ttl=60)
    for namespace, entity, resource in EVERYWHERE:
        await handle(cache, namespace, entity).set(resource, "cached")
    return cache


async def still_cached(cache: Cache) -> list[tuple[str, str | None, str]]:
    return [
        (namespace, entity, resource)
        for namespace, entity, resource in EVERYWHERE
        if await handle(cache, namespace, entity).get(resource) == "cached"
    ]


async def test_one_resource_of_one_entity() -> None:
    cache = await filled()
    await cache.namespace("user").scope(1).invalidate("profile")
    assert await still_cached(cache) == [where for where in EVERYWHERE if where != EVERYWHERE[1]]


async def test_one_resource_that_belongs_to_no_entity() -> None:
    cache = await filled()
    await cache.namespace("user").invalidate("defaults")
    assert await still_cached(cache) == EVERYWHERE[1:]


async def test_everything_of_one_entity() -> None:
    cache = await filled()
    await cache.namespace("user").scope(1).invalidate()
    assert await still_cached(cache) == [EVERYWHERE[0], EVERYWHERE[3], EVERYWHERE[4]]


async def test_everything_in_a_namespace_for_every_entity_and_for_none() -> None:
    cache = await filled()
    await cache.namespace("user").invalidate()
    assert await still_cached(cache) == [EVERYWHERE[4]]


async def test_everything_in_the_cache() -> None:
    cache = await filled()
    await cache.invalidate()
    assert await still_cached(cache) == []


async def test_what_is_set_after_an_invalidation_is_served() -> None:
    cache = await filled()
    ada = cache.namespace("user").scope(1)
    await ada.invalidate()
    await ada.set("profile", "cached")
    assert await ada.get("profile") == "cached"
    assert await ada.get("settings") is None


type Invalidate = Callable[[Cache], Awaitable[None]]

LEVELS: dict[str, Invalidate] = {
    "the resource": lambda cache: cache.namespace("user").scope(1).invalidate("profile"),
    "the entity": lambda cache: cache.namespace("user").scope(1).invalidate(),
    "the namespace": lambda cache: cache.namespace("user").invalidate(),
    "the cache": lambda cache: cache.invalidate(),
}


@pytest.mark.parametrize("level", LEVELS)
async def test_a_value_made_while_its_place_was_invalidated_is_not_kept_as_fresh(
    level: str,
) -> None:
    # The value was worked out from what was true before the invalidation. Whoever asked
    # gets it, and nobody after them does.
    cache = Cache(clock=FrozenClock(), ttl=60)
    ada = cache.namespace("user").scope(1)

    async def make() -> str:
        await LEVELS[level](cache)  # the data changed while this was being loaded
        return "loaded before the change"

    assert await ada.get_or_set("profile", make) == "loaded before the change"
    assert await ada.get("profile", default="nothing") == "nothing"


async def test_a_token_the_store_has_dropped_makes_a_miss_and_never_a_stale_hit() -> None:
    store = MemoryStore(max_cached=1)  # which keeps very few tokens
    cache = Cache(store, clock=FrozenClock(), ttl=60)
    ada = cache.namespace("user").scope(1)
    await ada.set("profile", "cached")
    for number in range(200):
        await cache.namespace(f"other-{number}").get("anything")
    assert await ada.get("profile", default="nothing") == "nothing"


async def test_invalidating_removes_nothing_from_the_store_and_purging_does() -> None:
    store = MemoryStore()
    cache = Cache(store, clock=FrozenClock(), ttl=60)
    users = cache.namespace("user")
    for number in range(5):
        await users.scope(number).set("profile", "cached")
    await users.invalidate()
    assert await users.scope(1).get("profile") is None
    assert await users.purge() == 5  # they were all still there, unreadable
    assert await store.sweep("pace:c:", limit=100) == 0


class CountingSweeps:
    """A memory store that notes how many values each sweep removed."""

    def __init__(self) -> None:
        self.inner = MemoryStore()
        self.sweeps: list[int] = []

    async def read(
        self, key: str, tokens: Sequence[str], *, now: float | None
    ) -> tuple[Entry | None, tuple[str, ...]]:
        return await self.inner.read(key, tokens, now=now)

    async def write(  # noqa: PLR0913 - the protocol's own arguments
        self,
        key: str,
        value: bytes,
        *,
        tokens: Sequence[str],
        seen: Sequence[str] | None,
        ttl: float,
        now: float | None,
    ) -> None:
        await self.inner.write(key, value, tokens=tokens, seen=seen, ttl=ttl, now=now)

    async def remove(self, key: str) -> None:
        await self.inner.remove(key)

    async def replace(self, token: str) -> None:
        await self.inner.replace(token)

    async def sweep(self, prefix: str, *, limit: int) -> int:
        removed = await self.inner.sweep(prefix, limit=limit)
        self.sweeps.append(removed)
        return removed


async def test_a_purge_works_through_the_store_a_batch_at_a_time() -> None:
    store = CountingSweeps()
    cache = Cache(store, clock=FrozenClock(), ttl=60)
    users = cache.namespace("user")
    for number in range(1203):
        await users.scope(number % 7).set(f"thing-{number}", number)
    assert await users.purge() == 1203
    assert store.sweeps == [500, 500, 203]


async def test_a_purge_takes_what_is_under_its_own_level_and_nothing_else() -> None:
    store = MemoryStore()
    clock = FrozenClock()
    cache = Cache(store, clock=clock, ttl=60)
    other = Cache(store, clock=clock, ttl=60, prefix="pace2")
    await other.namespace("user").set("defaults", "cached")
    await cache.namespace("users").set("defaults", "cached")  # one letter more than "user"
    for namespace, entity, resource in EVERYWHERE:
        await handle(cache, namespace, entity).set(resource, "cached")

    assert await cache.namespace("user").scope(1).purge() == 2
    assert await still_cached(cache) == [EVERYWHERE[0], EVERYWHERE[3], EVERYWHERE[4]]
    assert await cache.namespace("user").purge() == 2
    assert await still_cached(cache) == [EVERYWHERE[4]]
    assert await cache.namespace("users").get("defaults") == "cached"
    assert await cache.purge() == 2  # the team's, and the namespace "users"
    assert await still_cached(cache) == []
    assert await other.namespace("user").get("defaults") == "cached"


async def test_a_resource_to_invalidate_has_to_be_a_name() -> None:
    users = Cache(ttl=60).namespace("user")
    with pytest.raises(ValueError, match="resource must not be empty"):
        await users.invalidate("")
    with pytest.raises(TypeError, match="resource must be text"):
        await users.invalidate(cast("str", 5))
