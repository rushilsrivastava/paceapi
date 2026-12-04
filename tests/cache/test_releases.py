"""A cache that keeps each release's values apart, and one that waits only so long for its store."""

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence

import pytest

from paceapi import Cache, MemoryStore
from paceapi.observe import CacheErrorEvent, CacheEvent
from paceapi.stores.caching import Entry
from paceapi.testing import FrozenClock

pytestmark = pytest.mark.anyio


async def test_each_release_keeps_its_values_to_itself() -> None:
    # Two versions of an app run side by side while one replaces the other, and what
    # one of them cached may not be what the other can read.
    store, clock = MemoryStore(), FrozenClock()
    old = Cache(store, clock=clock, ttl=60, release="1f3a")
    new = Cache(store, clock=clock, ttl=60, release="9c2e")

    async def as_the_old_release_makes_it() -> str:
        return "old"

    async def as_the_new_release_makes_it() -> str:
        return "new"

    ada_then, ada_now = old.namespace("user").entity(1), new.namespace("user").entity(1)
    assert await ada_then.get_or_set("profile", as_the_old_release_makes_it) == "old"
    assert await ada_now.get_or_set("profile", as_the_new_release_makes_it) == "new"
    assert await ada_then.get("profile") == "old"
    assert await ada_now.get("profile") == "new"
    entry, _ = await store.read("pace:c:{user:e=1}:r=9c2e:profile", [], now=clock.now())
    assert entry is not None


async def test_an_invalidation_by_one_release_reaches_every_release() -> None:
    store = MemoryStore()
    old, new = Cache(store, ttl=60, release="1f3a"), Cache(store, ttl=60, release="9c2e")
    ada_then, ada_now = old.namespace("user").entity(1), new.namespace("user").entity(1)
    await ada_then.set("profile", "old")
    await ada_now.set("profile", "new")  # a value is set because the data has changed,
    assert await ada_then.get("profile") is None  # which the other release has to hear of
    assert await ada_now.get("profile") == "new"
    await ada_now.invalidate("profile")
    assert await ada_now.get("profile") is None
    assert await new.namespace("user").purge() == 2  # and a purge removes every release's


async def test_a_namespace_can_be_kept_from_one_release_to_the_next() -> None:
    store, clock = MemoryStore(), FrozenClock()
    old = Cache(store, clock=clock, ttl=60, release="1f3a")
    new = Cache(store, clock=clock, ttl=60, release="9c2e")
    await old.namespace("geo", persistent=True).set("countries", ["NZ"])
    assert await new.namespace("geo", persistent=True).get("countries") == ["NZ"]
    assert await new.namespace("geo", persistent=True).entity(1).get("countries") is None
    entry, _ = await store.read("pace:c:{geo:-:countries}", [], now=clock.now())
    assert entry is not None
    # Without a release there is nothing to keep apart, and the names are as ever.
    plain = Cache(store, clock=clock, ttl=60)
    assert await plain.namespace("geo").get("countries") == ["NZ"]
    assert await plain.namespace("geo", persistent=True).get("countries") == ["NZ"]


async def test_a_cached_function_is_kept_for_its_release() -> None:
    store = MemoryStore()
    calls: list[str] = []

    def build(release: str) -> Cache:
        return Cache(store, ttl=60, release=release)

    async def count(user_id: int) -> int:
        calls.append("called")
        return user_id

    old = build("1f3a").namespace("user").cached("count", entity="user_id")(count)
    new = build("9c2e").namespace("user").cached("count", entity="user_id")(count)
    assert await old(1) == await old(1) == await new(1) == await new(1) == 1
    assert calls == ["called", "called"]


@pytest.mark.parametrize(
    ("release", "error"), [("", ValueError), ("  ", ValueError), (7, TypeError)]
)
def test_a_release_is_a_name(release: object, error: type[Exception]) -> None:
    with pytest.raises(error, match="release must"):
        Cache(release=release)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


def test_whether_a_namespace_is_kept_across_releases_is_yes_or_no() -> None:
    with pytest.raises(TypeError, match="persistent must be True or False"):
        Cache().namespace("geo", persistent="yes")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


# A store that takes too long


class Slow:
    """A memory store in which the named calls never finish, or take a while."""

    def __init__(self, *stuck: str, sweep_takes: float = 0.0) -> None:
        self.inner = MemoryStore()
        self.stuck = set(stuck)
        self.sweep_takes = sweep_takes

    async def _wait(self, call: str) -> None:
        if call in self.stuck:
            await asyncio.Event().wait()

    async def read(
        self, key: str, tokens: Sequence[str], *, now: float | None
    ) -> tuple[Entry | None, tuple[str, ...]]:
        await self._wait("read")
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
        await self._wait("write")
        return await self.inner.write(
            key, value, tokens=tokens, seen=seen, ttl=ttl, now=now, renew=renew
        )

    async def remove(self, key: str, *, renew: str | None = None) -> None:
        await self._wait("remove")
        await self.inner.remove(key, renew=renew)

    async def replace(self, token: str) -> None:
        await self._wait("replace")
        await self.inner.replace(token)

    async def sweep(self, prefix: str) -> int:
        await asyncio.sleep(self.sweep_takes)
        return await self.inner.sweep(prefix)


class Listening:
    def __init__(self) -> None:
        self.errors: list[CacheErrorEvent] = []

    def on_cache(self, event: CacheEvent) -> None: ...

    def on_cache_error(self, event: CacheErrorEvent) -> None:
        self.errors.append(event)


async def test_a_read_the_store_takes_too_long_over_is_a_miss() -> None:
    listening = Listening()
    cache = Cache(Slow("read"), ttl=60, store_timeout=0.02, observers=[listening])
    users = cache.namespace("user")
    assert await asyncio.wait_for(users.get("name", "nobody"), 5) == "nobody"

    async def make() -> str:
        return "made"

    assert await asyncio.wait_for(users.get_or_set("name", make), 5) == "made"
    assert [type(told.error) for told in listening.errors] == [TimeoutError, TimeoutError]
    assert listening.errors[0].operation == "get"


@pytest.mark.parametrize("stuck", ["write", "remove", "replace"])
async def test_a_change_the_store_takes_too_long_over_is_an_error(stuck: str) -> None:
    users = Cache(Slow(stuck), ttl=60, store_timeout=0.02).namespace("user")
    changes: dict[str, Callable[[], Awaitable[None]]] = {
        "write": lambda: users.set("name", "Ada"),
        "remove": lambda: users.delete("name"),
        "replace": users.invalidate,
    }
    began = time.perf_counter()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(changes[stuck](), 5)
    assert time.perf_counter() - began < 2  # the cache's own timeout, and not this test's


async def test_a_purge_is_given_as_long_as_it_needs() -> None:
    cache = Cache(Slow(sweep_takes=0.1), ttl=60, store_timeout=0.02)
    await cache.namespace("user").set("name", "Ada")
    assert await cache.purge() == 1


async def test_with_no_timeout_a_cache_waits_for_its_store() -> None:
    users = Cache(Slow("read"), ttl=60, store_timeout=None).namespace("user")
    waiting = asyncio.create_task(users.get("name"))
    await asyncio.sleep(0.05)
    assert not waiting.done()
    waiting.cancel()


@pytest.mark.parametrize("timeout", [0, -1, float("inf")])
def test_a_timeout_is_more_than_nothing_and_not_for_ever(timeout: float) -> None:
    with pytest.raises(ValueError, match="store_timeout must be more than zero and finite"):
        Cache(store_timeout=timeout)
