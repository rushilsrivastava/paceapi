"""Invalidating a cache at any level, and clearing out what is left behind."""

import asyncio
import logging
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
    return found if entity is None else found.entity(entity)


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
    await cache.namespace("user").entity(1).invalidate("profile")
    assert await still_cached(cache) == [where for where in EVERYWHERE if where != EVERYWHERE[1]]


async def test_one_resource_that_belongs_to_no_entity() -> None:
    cache = await filled()
    await cache.namespace("user").invalidate("defaults")
    assert await still_cached(cache) == EVERYWHERE[1:]


async def test_everything_of_one_entity() -> None:
    cache = await filled()
    await cache.namespace("user").entity(1).invalidate()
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
    ada = cache.namespace("user").entity(1)
    await ada.invalidate()
    await ada.set("profile", "cached")
    assert await ada.get("profile") == "cached"
    assert await ada.get("settings") is None


type Invalidate = Callable[[Cache], Awaitable[None]]

LEVELS: dict[str, Invalidate] = {
    "the resource": lambda cache: cache.namespace("user").entity(1).invalidate("profile"),
    "the entity": lambda cache: cache.namespace("user").entity(1).invalidate(),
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
    ada = cache.namespace("user").entity(1)

    async def make() -> str:
        await LEVELS[level](cache)  # the data changed while this was being loaded
        return "loaded before the change"

    assert await ada.get_or_set("profile", make) == "loaded before the change"
    assert await ada.get("profile", default="nothing") == "nothing"


CHANGES: dict[str, Invalidate] = {
    "set": lambda cache: cache.namespace("user").entity(1).set("profile", "set meanwhile"),
    "deleted": lambda cache: cache.namespace("user").entity(1).delete("profile"),
}


@pytest.mark.parametrize(("change", "left"), [("set", "set meanwhile"), ("deleted", "nothing")])
async def test_a_value_made_while_its_place_was_set_or_deleted_is_not_kept(
    change: str, left: str
) -> None:
    # Whoever sets or deletes a value knows something the loader did not. What the loader
    # read before that is not kept, and what was set is still there when it arrives.
    clock = FrozenClock()
    cache = Cache(clock=clock, ttl=60)
    ada = cache.namespace("user").entity(1)

    async def make() -> str:
        await CHANGES[change](cache)  # the data changed while this was being loaded
        return "loaded before the change"

    assert await ada.get_or_set("profile", make) == "loaded before the change"
    assert await ada.get("profile", "nothing") == left
    clock.advance(59)
    assert await ada.get("profile", "nothing") == left


class Counting:
    """A memory store that counts the calls made to it, and can hold one back."""

    def __init__(self) -> None:
        self.inner = MemoryStore()
        self.calls: list[str] = []

    async def read(
        self, key: str, tokens: Sequence[str], *, now: float | None
    ) -> tuple[Entry | None, tuple[str, ...]]:
        self.calls.append("read")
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
        renew: str | None = None,
    ) -> bool:
        self.calls.append("write")
        return await self.inner.write(
            key, value, tokens=tokens, seen=seen, ttl=ttl, now=now, renew=renew
        )

    async def remove(self, key: str, *, renew: str | None = None) -> None:
        self.calls.append("remove")
        await self.inner.remove(key, renew=renew)

    async def replace(self, token: str) -> None:
        self.calls.append("replace")
        await self.inner.replace(token)

    async def sweep(self, prefix: str) -> int:
        self.calls.append("sweep")
        return await self.inner.sweep(prefix)


async def test_each_thing_a_cache_does_is_one_call_to_its_store() -> None:
    store = Counting()
    ada = Cache(store, clock=FrozenClock(), ttl=60).namespace("user").entity(1)
    await ada.set("profile", "cached")
    await ada.get("profile")
    await ada.delete("profile")
    await ada.invalidate()
    assert store.calls == ["write", "read", "remove", "replace"]


async def test_a_value_loaded_before_an_invalidation_does_not_replace_one_loaded_after() -> None:
    # The slow load began first and ends last. What it brings is out of date, and must
    # not take the place of what was loaded since.
    cache = Cache(clock=FrozenClock(), ttl=60)
    ada = cache.namespace("user").entity(1)
    slow_may_end = asyncio.Event()
    made: list[str] = []

    async def slow() -> str:
        await slow_may_end.wait()
        made.append("before the change")
        return "before the change"

    async def quick() -> str:
        made.append("after the change")
        return "after the change"

    slow_load = asyncio.create_task(ada.get_or_set("profile", slow))
    for _ in range(3):
        await asyncio.sleep(0)
    await ada.invalidate()
    assert await ada.get_or_set("profile", quick) == "after the change"
    slow_may_end.set()
    assert await slow_load == "before the change"  # whoever asked for it gets it
    assert await ada.get_or_set("profile", quick) == "after the change"
    assert made == ["after the change", "before the change"]  # and nothing was loaded again


async def test_a_token_the_store_has_dropped_makes_a_miss_and_never_a_stale_hit() -> None:
    store = MemoryStore(max_cached=200)  # with room for 464 tokens that values are under
    cache = Cache(store, clock=FrozenClock(), ttl=60)
    ada = cache.namespace("user").entity(1)
    await ada.set("profile", "cached")
    for number in range(199):  # three tokens of its own for each: more than there is room for
        await cache.namespace(f"other-{number}").entity(number).set("anything", number)
    # Her value is still in the store, and the tokens it was written under are not.
    entry, _ = await store.read("pace:c:{user:e=1}:profile", [], now=0.0)
    assert entry is not None
    assert await ada.get("profile", default="nothing") == "nothing"


async def test_invalidating_removes_nothing_from_the_store_and_purging_does() -> None:
    store = MemoryStore()
    cache = Cache(store, clock=FrozenClock(), ttl=60)
    users = cache.namespace("user")
    for number in range(5):
        await users.entity(number).set("profile", "cached")
    await users.invalidate()
    assert await users.entity(1).get("profile") is None
    assert await users.purge() == 5  # they were all still there, unreadable
    assert await store.sweep("pace:c:") == 0


async def test_a_purge_of_a_great_many_values_removes_them_all_and_lets_other_work_go_on() -> None:
    cache = Cache(clock=FrozenClock(), ttl=60)
    users = cache.namespace("user")
    for number in range(3203):
        await users.entity(number % 7).set(f"thing-{number}", number)
    turns = 0

    async def other_work() -> None:
        nonlocal turns
        while True:
            turns += 1
            await asyncio.sleep(0)

    working = asyncio.create_task(other_work())
    try:
        assert await users.purge() == 3203
    finally:
        working.cancel()
    assert turns >= 3
    assert await users.purge() == 0


async def test_a_purge_takes_what_is_under_its_own_level_and_nothing_else() -> None:
    store = MemoryStore()
    clock = FrozenClock()
    cache = Cache(store, clock=clock, ttl=60)
    other = Cache(store, clock=clock, ttl=60, prefix="pace2")
    await other.namespace("user").set("defaults", "cached")
    await cache.namespace("users").set("defaults", "cached")  # one letter more than "user"
    for namespace, entity, resource in EVERYWHERE:
        await handle(cache, namespace, entity).set(resource, "cached")

    assert await cache.namespace("user").entity(1).purge() == 2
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


class WithoutSweep:
    """A cache store that has no prefix sweep, as Memcached cannot enumerate keys."""

    def __init__(self) -> None:
        self.inner = MemoryStore()
        self.replaced: list[str] = []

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
        renew: str | None = None,
    ) -> bool:
        return await self.inner.write(
            key, value, tokens=tokens, seen=seen, ttl=ttl, now=now, renew=renew
        )

    async def remove(self, key: str, *, renew: str | None = None) -> None:
        await self.inner.remove(key, renew=renew)

    async def replace(self, token: str) -> None:
        self.replaced.append(token)
        await self.inner.replace(token)


async def test_a_purge_on_a_store_without_sweep_invalidates_and_removes_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = WithoutSweep()
    cache = Cache(store, clock=FrozenClock(), ttl=60)
    users = cache.namespace("user")
    ada = users.entity(1)
    with caplog.at_level(logging.INFO, logger="paceapi"):
        for target in (ada, users, cache):
            await ada.set("profile", "Ada")
            assert await ada.get("profile") == "Ada"
            assert await target.purge() == 0
            assert await ada.get("profile") is None
    assert len(store.replaced) == 3
    # It is said once for the cache, however often and wherever it is purged.
    assert [record.levelname for record in caplog.records] == ["WARNING"]
    assert caplog.records[0].getMessage() == (
        "This cache's store, WithoutSweep, cannot remove values by prefix. purge() invalidated "
        "everything it covers and removed nothing: call invalidate() instead."
    )
    await ada.set("profile", "Ada")
    # O(1) invalidation still works cleanly.
    await ada.invalidate("profile")
    assert await ada.get("profile") is None


async def test_a_purge_says_nothing_while_the_cache_is_off_and_each_cache_says_it_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.INFO, logger="paceapi"):
        assert await Cache(WithoutSweep(), clock=FrozenClock(), ttl=60).purge() == 0
        assert len(caplog.records) == 1
        # Another cache has not said it yet. While it is off it changes nothing and is silent.
        store = WithoutSweep()
        cache = Cache(store, clock=FrozenClock(), ttl=60)
        with cache.disabled():
            assert await cache.purge() == 0
            assert await cache.namespace("user").entity(1).purge() == 0
        assert store.replaced == []
        assert len(caplog.records) == 1
        # On again, it says so itself: what one cache has said does not silence another.
        assert await cache.purge() == 0
        assert len(caplog.records) == 2
