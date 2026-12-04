"""A cache that is turned off: nothing is read from its store, and nothing kept in it."""

import asyncio
from collections.abc import Awaitable, Callable, Sequence

import pytest
from pydantic import BaseModel
from redis.asyncio import Redis

from paceapi import Cache, MemoryStore
from paceapi.observe import CacheErrorEvent, CacheEvent
from paceapi.stores.caching import Entry
from paceapi.stores.redis import RedisStore
from paceapi.testing import FrozenClock

pytestmark = pytest.mark.anyio


class Recording:
    """A memory store that notes everything it is asked, and can be made to act as it is."""

    def __init__(self) -> None:
        self.inner = MemoryStore()
        self.asked: list[str] = []
        self.at: dict[str, Callable[[], Awaitable[None]]] = {}

    async def _note(self, what: str) -> None:
        self.asked.append(what)
        if what in self.at:
            await self.at[what]()

    async def read(
        self, key: str, tokens: Sequence[str], *, now: float | None
    ) -> tuple[Entry | None, tuple[str, ...]]:
        found = await self.inner.read(key, tokens, now=now)
        await self._note("read")
        return found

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
        await self._note("write")
        return await self.inner.write(
            key, value, tokens=tokens, seen=seen, ttl=ttl, now=now, renew=renew
        )

    async def remove(self, key: str, *, renew: str | None = None) -> None:
        await self._note("remove")
        await self.inner.remove(key, renew=renew)

    async def replace(self, token: str) -> None:
        await self._note(f"replace {token}")
        await self.inner.replace(token)
        if "replaced" in self.at:
            await self.at["replaced"]()

    async def sweep(self, prefix: str) -> int:
        await self._note("sweep")
        return await self.inner.sweep(prefix)

    async def acquire(self, name: str, *, ttl: float) -> str | None:
        await self._note("acquire")
        return await self.inner.acquire(name, ttl=ttl)

    async def release(self, name: str, held: str) -> None:
        await self._note("release")
        await self.inner.release(name, held)


class Watching:
    def __init__(self) -> None:
        self.told: list[tuple[str | None, str | None, str | None, str]] = []
        self.errors: list[CacheErrorEvent] = []

    def on_cache(self, event: CacheEvent) -> None:
        self.told.append((event.namespace, event.entity, event.resource, event.outcome))

    def on_cache_error(self, event: CacheErrorEvent) -> None:
        self.errors.append(event)


class Counter:
    def __init__(self) -> None:
        self.calls = 0

    async def next(self) -> int:
        self.calls += 1
        return self.calls


class Point(BaseModel):
    x: int


def fails() -> None:
    msg = "in the block"
    raise RuntimeError(msg)


async def test_a_cache_that_is_off_makes_every_value_and_never_asks_its_store() -> None:
    store, watching = Recording(), Watching()
    users = Cache(store, ttl=60, enabled=False, observers=[watching]).namespace("user")
    counter = Counter()
    assert await users.get_or_set("count", counter.next) == 1
    assert await users.get_or_set("count", counter.next, lock=True) == 2
    await users.entity(7).set("name", "Ada")
    assert await users.entity(7).get("name") is None
    assert await users.get("name", "nobody") == "nobody"
    await users.delete("name")
    assert store.asked == []
    assert watching.errors == []
    assert watching.told == [  # once for each thing it was asked, and about that thing
        ("user", None, "count", "skip"),
        ("user", None, "count", "skip"),
        ("user", "7", "name", "skip"),
        ("user", "7", "name", "skip"),
        ("user", None, "name", "skip"),
        ("user", None, "name", "skip"),
    ]


async def test_a_cache_that_is_off_invalidates_nothing_in_its_store() -> None:
    store, watching = Recording(), Watching()
    cache = Cache(store, ttl=60, enabled=False, observers=[watching])
    users = cache.namespace("user")
    await users.invalidate("profile")
    await users.entity(1).invalidate()
    await users.invalidate()
    await cache.invalidate()
    assert await users.entity(1).purge() == 0
    assert await users.purge() == 0
    assert await cache.purge() == 0
    assert store.asked == []
    assert watching.told == [
        ("user", None, "profile", "skip"),
        ("user", "1", None, "skip"),
        ("user", None, None, "skip"),
        (None, None, None, "skip"),
        ("user", "1", None, "skip"),
        ("user", None, None, "skip"),
        (None, None, None, "skip"),
    ]


async def test_functions_are_called_each_time_and_nothing_is_done_after_one_that_changes() -> None:
    store, watching = Recording(), Watching()
    users = Cache(store, ttl=60, enabled=False, observers=[watching]).namespace("user")
    counter = Counter()

    @users.cached("count", entity="user_id", stale=30, lock=True)
    async def count(user_id: int) -> int:
        return await counter.next()

    @users.cached("early", refresh_after=10)
    async def early() -> int:
        return await counter.next()

    @users.invalidates("count", entity="user_id")
    async def change(user_id: int) -> str:
        return "changed"

    assert [await count(1), await count(1), await early(), await early()] == [1, 2, 3, 4]
    assert await change(1) == "changed"
    assert store.asked == []
    assert watching.errors == []
    assert watching.told[-1] == ("user", "1", "count", "skip")
    assert len(watching.told) == 5


async def test_a_store_that_is_not_there_is_never_missed() -> None:
    # What the switch is for: the app runs where its Redis does not.
    nowhere = Redis.from_url("redis://127.0.0.1:1")  # pyright: ignore[reportUnknownMemberType]
    watching = Watching()
    try:
        things = Cache(RedisStore(nowhere), ttl=60, enabled=False, observers=[watching]).namespace(
            "thing"
        )
        counter = Counter()
        assert await things.get_or_set("count", counter.next, lock=True) == 1
        await things.set("name", "Ada")
        await things.invalidate()
        assert watching.errors == []
    finally:
        await nowhere.aclose()


async def test_what_comes_back_is_what_a_cache_that_is_on_gives_back() -> None:
    # Off in the tests and on in production, it must not hand out one type here and another there.
    async def pair() -> tuple[int, int]:
        return (1, 2)

    async def point() -> Point:
        return Point(x=1)

    for cache in (Cache(ttl=60), Cache(ttl=60, enabled=False)):
        things = cache.namespace("thing")
        assert await things.get_or_set("pair", pair) == [1, 2]  # as JSON keeps it
        assert await things.get_or_set("point", point, type=Point) == Point(x=1)


async def test_a_cache_can_be_turned_off_for_the_length_of_a_block() -> None:
    cache = Cache(ttl=60)
    things = cache.namespace("thing")
    counter = Counter()
    on: list[bool] = [cache.enabled]
    assert await things.get_or_set("count", counter.next) == 1
    with cache.disabled():
        on.append(cache.enabled)
        assert await things.get_or_set("count", counter.next) == 2
        with cache.disabled():
            assert await things.get_or_set("count", counter.next) == 3
        on.append(cache.enabled)  # the inner block put back what it found
    on.append(cache.enabled)
    # What was kept before is still there: nothing was read, kept or changed meanwhile.
    assert await things.get_or_set("count", counter.next) == 1
    with pytest.raises(RuntimeError, match="in the block"), cache.disabled():
        fails()
    on.append(cache.enabled)
    assert on == [True, False, False, True, True]


async def test_blocks_that_overlap_leave_the_cache_as_it_was() -> None:
    # Two tests' fixtures, or two tasks: whichever ends first must not turn it on for the other.
    cache = Cache(ttl=60)
    seen: list[bool] = []

    async def first() -> None:
        with cache.disabled():
            await asyncio.sleep(0.02)
        seen.append(cache.enabled)  # the other block is still open

    async def second() -> None:
        await asyncio.sleep(0.01)
        with cache.disabled():
            await asyncio.sleep(0.02)
            seen.append(cache.enabled)

    await asyncio.gather(first(), second())
    assert seen == [False, False]
    assert cache.enabled


async def test_a_block_does_not_turn_on_a_cache_that_was_turned_off() -> None:
    cache = Cache(ttl=60, enabled=False)
    on: list[bool] = []
    with cache.disabled():
        cache.enabled = True  # asked for inside a block, it waits for the block to end
        on.append(cache.enabled)
    on.append(cache.enabled)
    cache.enabled = False
    with cache.disabled():
        pass
    on.append(cache.enabled)
    assert on == [False, True, False]


async def test_a_cache_can_be_turned_off_and_on_while_it_runs() -> None:
    store = Recording()
    cache = Cache(store, ttl=60)
    things = cache.namespace("thing")
    await things.set("name", "Ada")
    cache.enabled = False
    assert await things.get("name") is None
    counter = Counter()
    assert await things.get_or_set("count", counter.next) == 1  # made, and not kept
    cache.enabled = True
    asked = len(store.asked)
    assert await things.get("name") == "Ada"  # nothing was changed meanwhile: it is still good
    assert store.asked[asked:] == ["read"]
    with pytest.raises(TypeError, match="enabled must be True or False"):
        cache.enabled = "yes"  # type: ignore[assignment]  # pyright: ignore[reportAttributeAccessIssue]  # ty: ignore[invalid-assignment]
    with pytest.raises(TypeError, match="enabled must be True or False"):
        Cache(enabled=1)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


@pytest.mark.parametrize("change", ["set", "delete", "invalidate", "purge", "invalidates"])
async def test_a_change_that_was_dropped_is_made_good_before_anything_is_read_again(
    change: str,
) -> None:
    # The database says Grace now. The cache was off when it was told, and still has Ada.
    store = Recording()
    cache = Cache(store, ttl=60)
    things = cache.namespace("thing")

    @things.invalidates("name")
    async def rename() -> None: ...

    await things.set("name", "Ada")
    await things.set("other", "kept")
    with cache.disabled():
        match change:
            case "set":
                await things.set("name", "Grace")
            case "delete":
                await things.delete("name")
            case "invalidate":
                await things.invalidate("name")
            case "purge":
                assert await things.purge() == 0
            case _:
                await rename()
    asked = len(store.asked)
    assert await things.get("name") is None  # not Ada: it may no longer be so
    assert await things.get("other") is None  # nor anything else that was kept before
    # Made out of date in one step, once, before the first read.
    assert store.asked[asked:] == ["replace pace:t", "read", "read"]
    await things.set("name", "Grace")
    assert await things.get("name") == "Grace"


@pytest.mark.parametrize("first", ["set", "delete", "invalidate"])
async def test_what_is_owed_is_made_good_before_a_change_as_well(first: str) -> None:
    # Made good afterwards, it would take what had just been set with it.
    store = Recording()
    cache = Cache(store, ttl=60)
    things = cache.namespace("thing")
    await things.set("other", "kept")
    with cache.disabled():
        await things.delete("name")
    asked = len(store.asked)
    match first:
        case "set":
            await things.set("new", 1)
        case "delete":
            await things.delete("new")
        case _:
            await things.invalidate("unrelated")
    assert store.asked[asked] == "replace pace:t"
    assert store.asked.count("replace pace:t") == 1
    assert await things.get("other") is None
    if first == "set":
        assert await things.get("new") == 1


async def test_what_is_owed_is_still_owed_if_the_store_fails_when_it_is_asked() -> None:
    store, watching = Recording(), Watching()
    cache = Cache(store, ttl=60, observers=[watching])
    things = cache.namespace("thing")
    await things.set("name", "Ada")
    with cache.disabled():
        await things.delete("name")

    async def down() -> None:
        del store.at["replace pace:t"]
        msg = "the store is down"
        raise ConnectionError(msg)

    store.at["replace pace:t"] = down
    assert await things.get("name") is None  # a read that fails is a miss, as ever
    assert [told.operation for told in watching.errors] == ["get"]
    assert await things.get("name") is None  # and the next one makes it good
    assert store.asked.count("replace pace:t") == 2


async def test_everyone_waits_for_what_is_owed_to_be_made_good() -> None:
    store = Recording()
    cache = Cache(store, ttl=60)
    things = cache.namespace("thing")
    await things.set("name", "Ada")
    with cache.disabled():
        await things.delete("name")
    may_go = asyncio.Event()

    async def held_up() -> None:
        await may_go.wait()

    store.at["replace pace:t"] = held_up
    reading = [asyncio.create_task(things.get("name")) for _ in range(3)]
    await asyncio.sleep(0.01)
    may_go.set()
    assert await asyncio.gather(*reading) == [None, None, None]
    assert store.asked.count("replace pace:t") == 1


async def test_a_change_dropped_while_what_is_owed_is_being_made_good_is_owed_as_well() -> None:
    # The token has been replaced in the store and the answer is on its way back. In that
    # moment another worker keeps a value under the new token, and this one is turned off
    # and told of a change to it. That change is a debt of its own: the first replacement
    # must not settle it.
    store = Recording()
    cache = Cache(store, ttl=60)
    things = cache.namespace("thing")
    elsewhere = Cache(store.inner, ttl=60).namespace("thing")
    await things.set("name", "Ada")
    with cache.disabled():
        await things.delete("name")

    async def meanwhile() -> None:
        del store.at["replaced"]
        await elsewhere.set("name", "Bob")
        with cache.disabled():
            await things.delete("name")  # Bob is out of date now, and nothing was told

    store.at["replaced"] = meanwhile
    assert await things.get("name") is None  # not Bob
    assert store.asked.count("replace pace:t") == 2


async def test_a_cache_turned_off_while_what_is_owed_is_made_good_asks_nothing_more() -> None:
    store = Recording()
    cache = Cache(store, ttl=60)
    things = cache.namespace("thing")
    await things.set("name", "Ada")
    with cache.disabled():
        await things.delete("name")

    async def turned_off() -> None:
        cache.enabled = False

    store.at["replaced"] = turned_off
    asked = len(store.asked)
    assert await things.get("name") is None
    assert store.asked[asked:] == ["replace pace:t"]  # and no read after it
    # A change asked for at such a moment is dropped like any other, and owed.
    cache.enabled = True
    with cache.disabled():
        await things.delete("name")
    asked = len(store.asked)
    await things.set("name", "Grace")  # settles, is turned off meanwhile, and is not written
    assert store.asked[asked:] == ["replace pace:t"]
    del store.at["replaced"]
    cache.enabled = True
    assert await things.get("name") is None
    assert store.asked[asked:] == ["replace pace:t", "replace pace:t", "read"]


async def test_nobody_starts_making_good_what_is_owed_once_the_cache_is_off() -> None:
    store, watching = Recording(), Watching()
    cache = Cache(store, ttl=60, observers=[watching])
    things = cache.namespace("thing")
    with cache.disabled():
        await things.delete("name")

    async def fails_and_is_turned_off() -> None:
        await asyncio.sleep(0.01)  # long enough for the other reader to be waiting
        cache.enabled = False
        msg = "the store is down"
        raise ConnectionError(msg)

    store.at["replace pace:t"] = fails_and_is_turned_off
    assert list(await asyncio.gather(things.get("name"), things.get("name"))) == [None, None]
    assert store.asked == ["replace pace:t"]  # the one that was waiting did not try as well
    assert [told.operation for told in watching.errors] == ["get"]


async def test_one_that_waits_for_a_lock_does_not_ask_for_it_again_once_the_cache_is_off() -> None:
    store = Recording()
    holder, waiter = Cache(store, ttl=60), Cache(store, ttl=60)
    may_finish = asyncio.Event()
    counter = Counter()

    async def slow() -> int:
        await may_finish.wait()
        return 100

    async def waiting() -> None:
        # The holder's two looks, the waiter's look, and now the waiter's first look again.
        if store.asked.count("read") == 4:
            waiter.enabled = False

    holding = asyncio.create_task(holder.namespace("thing").get_or_set("count", slow, lock=True))
    await asyncio.sleep(0.01)
    store.at["read"] = waiting
    assert await waiter.namespace("thing").get_or_set("count", counter.next, lock=True) == 1
    assert store.asked == ["read", "acquire", "read", "read", "acquire", "read"]
    del store.at["read"]
    may_finish.set()
    assert await holding == 100


async def test_a_load_in_flight_when_the_cache_is_turned_off_is_not_kept() -> None:
    store, watching = Recording(), Watching()
    cache = Cache(store, ttl=60, observers=[watching])
    things = cache.namespace("thing")
    may_finish = asyncio.Event()

    async def slow() -> int:
        await may_finish.wait()
        return 1

    await things.set("before", "kept")
    asked, told = len(store.asked), len(watching.told)
    loading = asyncio.create_task(things.get_or_set("slow", slow))
    await asyncio.sleep(0.01)
    cache.enabled = False
    may_finish.set()
    assert await loading == 1
    assert store.asked[asked:] == ["read"]
    # Told as what happened: it was looked for and not found, and then not kept.
    assert [outcome for *_, outcome in watching.told[told:]] == ["miss", "skip"]
    cache.enabled = True
    assert await things.get("slow") is None
    # A value that was made and not kept is no change: what was kept before is still good.
    assert await things.get("before") == "kept"
    assert "replace pace:t" not in store.asked


async def test_no_lock_is_asked_for_once_the_cache_is_off() -> None:
    store = Recording()
    cache = Cache(store, ttl=60)
    things = cache.namespace("thing")
    counter = Counter()

    async def turned_off() -> None:
        cache.enabled = False  # between the look and the load

    store.at["read"] = turned_off
    assert await things.get_or_set("count", counter.next, lock=True) == 1
    assert store.asked == ["read"]


async def test_nothing_is_made_again_behind_a_call_once_the_cache_is_off() -> None:
    store, clock = Recording(), FrozenClock()
    cache = Cache(store, clock=clock, ttl=60)
    counter = Counter()

    @cache.namespace("thing").cached("count", stale=30, lock=True)
    async def count() -> int:
        return await counter.next()

    assert await count() == 1
    clock.advance(70)
    asked = len(store.asked)
    assert await count() == 1  # served past its time, and another is to be made behind
    cache.enabled = False
    await cache.drain()
    assert counter.calls == 1  # but the cache was off by then, and it would not have been kept
    assert store.asked[asked:] == ["read"]
    cache.enabled = True
    assert await count() == 1
    await cache.drain()
    assert await count() == 2
