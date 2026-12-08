"""A store that keeps what it read from another in memory for a moment."""

import asyncio
import copy
from collections.abc import Callable, Sequence
from typing import cast

import pytest

from paceapi import Cache, Limiter, MemoryStore
from paceapi.stores.caching import (
    CacheStore,
    Entry,
    LockingStore,
    SelectiveSweepingStore,
    SweepingStore,
)
from paceapi.stores.tiered import TieredStore
from paceapi.testing import FrozenClock
from tests.stores.cache_conformance import (
    CacheStoreContract,
    SelectiveSweepingStoreContract,
    SweepingStoreContract,
)
from tests.stores.lock_conformance import LockingStoreContract

pytestmark = pytest.mark.anyio

T = ["t", "t:user"]


class Behind:
    """A memory store that counts what it is asked, and can hold a read up."""

    def __init__(self) -> None:
        self.inner = MemoryStore()
        self.reads = 0
        self.hold: asyncio.Event | None = None

    async def read(
        self, key: str, tokens: Sequence[str], *, now: float | None
    ) -> tuple[Entry | None, tuple[str, ...]]:
        self.reads += 1
        found = await self.inner.read(key, tokens, now=now)
        if self.hold is not None:
            await self.hold.wait()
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
        return await self.inner.write(
            key, value, tokens=tokens, seen=seen, ttl=ttl, now=now, renew=renew
        )

    async def remove(self, key: str, *, renew: str | None = None) -> None:
        await self.inner.remove(key, renew=renew)

    async def replace(self, token: str) -> None:
        await self.inner.replace(token)

    async def sweep(self, prefix: str) -> int:
        return await self.inner.sweep(prefix)

    async def sweep_if(self, prefix: str, gone: Callable[[str], bool]) -> int:
        return await self.inner.sweep_if(prefix, gone)


async def kept(store: CacheStore, key: str = "c:a", value: bytes = b"one") -> tuple[str, ...]:
    """Keep a value as a cache does: read the tokens, then write under them."""
    _, seen = await store.read(key, T, now=1000.0)
    assert await store.write(key, value, tokens=T, seen=seen, ttl=60.0, now=1000.0)
    return seen


class TestTieredStore(CacheStoreContract, SweepingStoreContract, SelectiveSweepingStoreContract):
    @pytest.fixture
    def store(self) -> TieredStore:
        self.behind = MemoryStore(max_cached=50)
        return TieredStore(self.behind, local_ttl=2.0)

    async def forget(self, store: CacheStore, token: str) -> None:
        for number in range(200):  # pushes the token out of the store behind
            name = f"t:other:{number}"
            await self.behind.write(
                f"c:{number}", b"v", tokens=[name], seen=None, ttl=60.0, now=1000.0
            )

    async def test_a_token_that_was_dropped_comes_back_with_a_value_it_never_had(
        self, store: CacheStore
    ) -> None:
        # The one rule a tiered store relaxes, and only for as long as it says: a token the
        # store behind dropped is another's change, and is seen once the copy's time is up.
        await store.write("c:a", b"value", tokens=["t:kept"], seen=None, ttl=60.0, now=1000.0)
        entry, (before,) = await store.read("c:a", ["t:kept"], now=1000.0)
        assert entry is not None
        await self.forget(store, "t:kept")
        entry, (still,) = await store.read("c:a", ["t:kept"], now=1001.9)
        assert entry is not None
        assert still == before
        entry, (after,) = await store.read("c:a", ["t:kept"], now=1002.0)
        assert after != before
        assert entry is None or entry.tokens != (after,)


class TestTieredStoreLocks(LockingStoreContract):
    @pytest.fixture
    def locks(self) -> TieredStore:
        return TieredStore(MemoryStore())


async def test_a_value_is_read_from_behind_once_and_then_from_memory_for_a_while() -> None:
    behind = Behind()
    store = TieredStore(behind, local_ttl=2.0)
    seen = await kept(behind)
    first, tokens = await store.read("c:a", T, now=1000.0)
    assert first == Entry(b"one", seen, 60.0)
    assert tokens == seen
    assert behind.reads == 2  # the one that kept it, and this one
    again, tokens = await store.read("c:a", T, now=1001.5)
    assert again == Entry(b"one", seen, 58.5)  # and its time goes on running out
    assert tokens == seen
    assert behind.reads == 2
    await store.read("c:a", T, now=1002.0)  # the copy's time is up
    assert behind.reads == 3
    await store.read("c:a", T, now=1003.9)
    assert behind.reads == 3
    await store.read("c:a", T, now=1004.0)  # counted from when it was read, each time
    assert behind.reads == 4


async def test_a_copy_is_gone_by_for_as_long_as_the_store_was_told() -> None:
    behind = Behind()
    store = TieredStore(behind, local_ttl=5.0)
    await kept(behind, "c:read")
    await store.read("c:read", T, now=1000.0)  # remembered by a read
    await kept(store, "c:written")  # and by a write
    before = behind.reads
    for key in ("c:read", "c:written"):
        await store.read(key, T, now=1004.9)
    assert behind.reads == before
    for key in ("c:read", "c:written"):
        await store.read(key, T, now=1005.0)
    assert behind.reads == before + 2


async def test_a_copy_does_not_outlive_its_value() -> None:
    behind = Behind()
    store = TieredStore(behind, local_ttl=30.0)
    _, seen = await behind.read("c:a", T, now=1000.0)
    await behind.write("c:a", b"brief", tokens=T, seen=seen, ttl=1.0, now=1000.0)
    assert (await store.read("c:a", T, now=1000.5))[0] == Entry(b"brief", seen, 0.5)
    gone, _ = await store.read("c:a", T, now=1001.0)
    assert gone is None


async def test_nothing_is_not_remembered() -> None:
    behind = Behind()
    store = TieredStore(behind)
    for _ in range(3):
        assert (await store.read("c:a", T, now=1000.0))[0] is None
    assert behind.reads == 3
    # Nor a value that is out of date already.
    seen = await kept(behind)
    await behind.replace("t:user")
    for _ in range(2):
        entry, current = await store.read("c:a", T, now=1000.0)
        assert entry is not None
        assert entry.tokens == seen != current
    assert behind.reads == 6


async def test_a_value_written_under_the_tokens_that_were_seen_is_remembered_at_once() -> None:
    behind = Behind()
    store = TieredStore(behind)
    seen = await kept(store)
    assert behind.reads == 1  # for the tokens
    assert await store.read("c:a", T, now=1000.0) == (Entry(b"one", seen, 60.0), seen)
    assert behind.reads == 1
    # One that was not kept is not remembered either.
    await behind.replace("t")
    assert not await store.write("c:b", b"late", tokens=T, seen=seen, ttl=60.0, now=1000.0)
    assert (await store.read("c:b", T, now=1000.0))[0] is None


async def test_whoever_changes_something_sees_the_change_at_once() -> None:
    behind = Behind()
    store = TieredStore(behind, local_ttl=30.0)
    seen = await kept(store)
    # Set: written under the tokens as they are, with the resource's renewed.
    await store.write("c:a", b"two", tokens=T, seen=None, ttl=60.0, now=1000.0, renew="t:user")
    entry, current = await store.read("c:a", T, now=1000.0)
    assert entry is not None
    assert (entry.value, entry.tokens) == (b"two", current)
    assert current != seen
    # Invalidated, at either level.
    for token in T:
        await store.read("c:a", T, now=1000.0)  # remembered again
        await store.replace(token)
        entry, current = await store.read("c:a", T, now=1000.0)
        assert entry is not None
        assert entry.tokens != current  # out of date, and seen to be
        await store.write("c:a", b"three", tokens=T, seen=current, ttl=60.0, now=1000.0)
    # Removed.
    await store.remove("c:a", renew="t:user")
    assert (await store.read("c:a", T, now=1000.0))[0] is None
    # Swept.
    await kept(store, "c:a")
    await kept(store, "c:b")
    assert await cast("SweepingStore", store).sweep("c:") == 2
    assert (await store.read("c:a", T, now=1000.0))[0] is None
    assert (await store.read("c:b", T, now=1000.0))[0] is None
    # Swept in part: the copy of what was removed is not gone by either.
    await kept(store, "c:a")
    await kept(store, "c:b")
    picking = cast("SelectiveSweepingStore", store)
    assert await picking.sweep_if("c:", lambda key: key == "c:a") == 1
    assert (await store.read("c:a", T, now=1000.0))[0] is None
    assert (await store.read("c:b", T, now=1000.0))[0] is not None


async def test_a_change_by_another_process_is_seen_when_the_copy_has_had_its_time() -> None:
    shared = MemoryStore()
    here, there = TieredStore(shared, local_ttl=2.0), TieredStore(shared, local_ttl=2.0)
    seen = await kept(here)
    await there.replace("t:user")
    stale, tokens = await here.read("c:a", T, now=1001.9)
    assert stale is not None
    assert stale.tokens == tokens == seen  # still taken for good: the bound, and no more
    fresh, tokens = await here.read("c:a", T, now=1002.0)
    assert fresh is not None
    assert fresh.tokens != tokens
    # What is made from a copy that was out of date is not kept.
    again = await kept(here, "c:b")
    await there.replace("t")
    assert not await here.write("c:b", b"late", tokens=T, seen=again, ttl=60.0, now=1000.5)


async def test_a_read_that_was_on_its_way_when_something_changed_is_not_remembered() -> None:
    behind = Behind()
    store = TieredStore(behind, local_ttl=30.0)
    await kept(behind)
    behind.hold = asyncio.Event()
    reading = asyncio.create_task(store.read("c:a", T, now=1000.0))
    await asyncio.sleep(0)
    await store.replace("t:user")  # while the read has the old tokens in hand
    behind.hold.set()
    behind.hold = None
    await reading
    entry, current = await store.read("c:a", T, now=1000.0)
    assert entry is not None
    assert entry.tokens != current
    assert behind.reads == 3  # and it was asked again, not answered from memory


async def test_a_set_makes_out_of_date_every_copy_under_the_token_it_renews() -> None:
    # Setting one value renews its resource's token: whatever else is filed under that
    # token, a cached function's values for other arguments, is out of date with it.
    behind = Behind()
    store = TieredStore(behind, local_ttl=30.0)
    await kept(store, "c:a")
    await kept(store, "c:b")
    await store.write("c:a", b"two", tokens=T, seen=None, ttl=60.0, now=1000.0, renew="t:user")
    before = behind.reads
    entry, current = await store.read("c:b", T, now=1000.0)
    assert behind.reads == before + 1  # asked for again, and not answered from memory
    assert entry is not None
    assert entry.tokens != current


async def test_a_read_that_was_on_its_way_when_everything_was_swept_is_not_remembered() -> None:
    behind = Behind()
    store = TieredStore(behind, local_ttl=30.0)
    await kept(behind)
    behind.hold = asyncio.Event()
    reading = asyncio.create_task(store.read("c:a", T, now=1000.0))
    await asyncio.sleep(0)
    assert (
        await cast("SweepingStore", store).sweep("c:") == 1
    )  # while the read has the value in hand
    behind.hold.set()
    behind.hold = None
    assert (await reading)[0] is not None
    before = behind.reads
    assert (await store.read("c:a", T, now=1000.0))[0] is None
    assert behind.reads == before + 1


async def test_a_copy_is_for_the_tokens_it_was_read_under() -> None:
    behind = Behind()
    store = TieredStore(behind, local_ttl=30.0)
    await kept(store)
    before = behind.reads
    await store.read("c:a", ["t", "t:other"], now=1000.0)  # the same key, filed otherwise
    assert behind.reads == before + 1


async def test_only_so_many_copies_are_remembered() -> None:
    behind = Behind()
    store = TieredStore(behind, max_entries=2)
    for key in ("c:a", "c:b", "c:c"):
        await kept(behind, key)
    for key in ("c:a", "c:b"):
        await store.read(key, T, now=1000.0)
    await store.read("c:a", T, now=1000.0)  # read again, so the other is the one to go
    await store.read("c:c", T, now=1000.0)
    before = behind.reads
    await store.read("c:a", T, now=1000.0)
    await store.read("c:c", T, now=1000.0)
    assert behind.reads == before
    await store.read("c:b", T, now=1000.0)
    assert behind.reads == before + 1


async def test_changes_too_many_to_remember_count_against_everything_older() -> None:
    behind = Behind()
    store = TieredStore(behind, local_ttl=30.0, max_entries=2)
    await kept(store)
    for number in range(3):
        await store.replace(f"t:other:{number}")
    before = behind.reads
    entry, current = await store.read("c:a", T, now=1000.0)
    assert entry is not None
    assert entry.tokens == current  # nothing of its own changed
    assert behind.reads == before + 1  # but it could not be told, so it was asked for again


async def test_a_cache_reads_through_it_and_is_out_of_date_no_longer_than_it_says() -> None:
    shared, clock = MemoryStore(), FrozenClock()
    here = Cache(TieredStore(shared, local_ttl=2.0), clock=clock, ttl=60).namespace("page")
    there = Cache(TieredStore(shared, local_ttl=2.0), clock=clock, ttl=60).namespace("page")
    made: list[int] = []

    async def make() -> int:
        made.append(1)
        return len(made)

    assert await here.get_or_set("home", make) == 1
    assert await there.get_or_set("home", make) == 1
    await there.invalidate("home")
    assert await there.get_or_set("home", make) == 2  # whoever invalidated sees it at once
    clock.advance(1.9)
    assert await here.get_or_set("home", make) == 1  # the other, not yet
    clock.advance(0.1)
    assert await here.get_or_set("home", make) == 2  # and now it does
    assert made == [1, 1]


async def test_a_lock_is_the_store_behinds_and_a_store_with_none_gives_none() -> None:
    behind = MemoryStore()
    store = TieredStore(behind)
    held = await cast("LockingStore", store).acquire("lock:a", ttl=30.0)
    assert held is not None
    assert await behind.acquire("lock:a", ttl=30.0) is None
    assert not hasattr(TieredStore(Behind()), "acquire")
    assert not hasattr(store, "something_else")
    assert cast("LockingStore", copy.copy(store)).acquire == behind.acquire
    # As when it is being copied or unpickled, with no store behind yet: it does not go
    # round in circles looking for one.
    assert not hasattr(TieredStore.__new__(TieredStore), "acquire")
    report = Cache(TieredStore(Behind()), ttl=60).namespace("report")
    with pytest.raises(TypeError, match="TieredStore cannot hold a lock"):
        report.cached("monthly", lock=True)


class BehindWithoutSweep:
    """A cache store with no prefix sweep."""

    def __init__(self) -> None:
        self.inner = MemoryStore()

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
        await self.inner.replace(token)


async def test_sweep_is_the_store_behinds_and_a_store_with_none_gives_none() -> None:
    store = TieredStore(BehindWithoutSweep())
    assert not hasattr(store, "sweep")
    assert not hasattr(store, "sweep_if")
    assert not hasattr(TieredStore.__new__(TieredStore), "sweep")
    cache = Cache(store, ttl=60)
    await cache.namespace("user").set("name", "Ada")
    assert await cache.namespace("user").get("name") == "Ada"
    assert await cache.purge() == 0
    assert await cache.namespace("user").get("name") is None
    assert await cache.purge_other_releases() == 0


def test_it_is_a_cache_store_and_not_a_limiters() -> None:
    store = TieredStore(MemoryStore())
    assert not hasattr(store, "apply")
    # The type checkers refuse it (the two comments below are errors if they are not
    # needed), and so does a limiter when it is made: one that could not count would let
    # every request through.
    with pytest.raises(TypeError, match="TieredStore has no apply"):
        Limiter(store)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"local_ttl": 0}, "local_ttl must be more than zero and finite"),
        ({"local_ttl": -1}, "local_ttl must be more than zero and finite"),
        ({"local_ttl": float("inf")}, "local_ttl must be more than zero and finite"),
        ({"local_ttl": float("nan")}, "local_ttl must be more than zero and finite"),
        ({"local_ttl": "2"}, "local_ttl must be a number of seconds"),
        ({"local_ttl": True}, "local_ttl must be a number of seconds"),
        ({"max_entries": True}, "max_entries must be a whole number, at least 1"),
        ({"max_entries": 0}, "max_entries must be a whole number, at least 1"),
        ({"max_entries": 1.5}, "max_entries must be a whole number, at least 1"),
    ],
)
def test_options_that_make_no_sense_are_refused(options: dict[str, object], message: str) -> None:
    with pytest.raises((TypeError, ValueError), match=message):
        TieredStore(MemoryStore(), **options)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError, match="store must be a cache's store"):
        TieredStore(object())  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError, match="an instance"):
        TieredStore(MemoryStore)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
