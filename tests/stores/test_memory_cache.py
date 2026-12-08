"""The memory store, as a cache keeps values in it."""

import asyncio

import pytest

from paceapi.ratelimit.algorithms import FixedWindow
from paceapi.rates import Rate
from paceapi.stores.caching import CacheStore
from paceapi.stores.limiting import Bucket
from paceapi.stores.memory import MemoryStore
from tests.stores.cache_conformance import (
    CacheStoreContract,
    SelectiveSweepingStoreContract,
    SweepingStoreContract,
)
from tests.stores.lock_conformance import LockingStoreContract

pytestmark = pytest.mark.anyio


class TestMemoryStore(CacheStoreContract, SweepingStoreContract, SelectiveSweepingStoreContract):
    @pytest.fixture
    def store(self) -> MemoryStore:
        return MemoryStore(max_cached=50)  # with room for 164 tokens that values are under

    async def forget(self, store: CacheStore, token: str) -> None:
        # Values written under enough other tokens push the one used longest ago out.
        for number in range(200):
            await store.write(
                f"c:other:{number}",
                b"value",
                tokens=[f"t:other:{number}"],
                seen=None,
                ttl=60.0,
                now=1000.0,
            )


class TestMemoryStoreLocks(LockingStoreContract):
    @pytest.fixture
    def locks(self) -> MemoryStore:
        return MemoryStore()


async def test_the_locks_a_memory_store_remembers_are_bounded() -> None:
    # A lock whose holder never lets go stays until its time is up. Thousands of them
    # must not stay for ever: the oldest makes room, which at worst lets a value be
    # made twice.
    store = MemoryStore(max_cached=10)
    first = await store.acquire("lock:0", ttl=3600.0)
    assert first is not None
    for number in range(1, 200):
        assert await store.acquire(f"lock:{number}", ttl=3600.0) is not None
    assert await store.acquire("lock:0", ttl=3600.0) is not None  # it had made room
    assert await store.acquire("lock:199", ttl=3600.0) is None  # and the newest had not


async def held(store: MemoryStore, *keys: str) -> list[str]:
    """Which of these keys the store still has a value for."""
    return [key for key in keys if (await store.read(key, ["t"], now=1005.0))[0] is not None]


async def test_at_its_bound_the_value_used_longest_ago_makes_room() -> None:
    store = MemoryStore(max_cached=2)
    for key in ("a", "b"):
        await store.write(key, b"value", tokens=["t"], seen=None, ttl=60.0, now=1000.0)
    await store.read("a", ["t"], now=1001.0)  # reading is using
    await store.write("c", b"value", tokens=["t"], seen=None, ttl=60.0, now=1002.0)
    assert await held(store, "a", "b", "c") == ["a", "c"]


async def test_a_value_past_its_time_is_dropped_when_it_is_asked_for() -> None:
    store = MemoryStore(max_cached=2)
    await store.write("a", b"value", tokens=["t"], seen=None, ttl=10.0, now=1000.0)
    await store.read("a", ["t"], now=1010.0)
    assert await store.sweep("a") == 0  # nothing was left to remove


@pytest.mark.parametrize(("others", "outcome"), [(64, "kept"), (65, "dropped")])
async def test_tokens_that_were_only_asked_for_are_bounded_and_a_dropped_one_comes_back_new(
    others: int, outcome: str
) -> None:
    store = MemoryStore(max_cached=1)  # which has room for 65 such tokens
    _, (first,) = await store.read("a", ["t:0"], now=1000.0)
    for number in range(1, others + 1):
        await store.read("a", [f"t:{number}"], now=1000.0)
    _, (again,) = await store.read("a", ["t:0"], now=1000.0)
    # A new one means that whatever was written under the old one reads as stale.
    assert ("kept" if again == first else "dropped") == outcome


def own(number: int | str) -> list[str]:
    """The tokens of one value: one that all share, and two of its own."""
    return ["t", f"t:{number}", f"t:{number}:r"]


async def fresh(store: MemoryStore, count: int) -> int:
    """How many of the first `count` values can still be read under the tokens they have."""
    good = 0
    for number in range(count):
        entry, current = await store.read(f"c:{number}", own(number), now=1000.0)
        good += entry is not None and entry.tokens == current
    return good


@pytest.mark.parametrize("written", ["as they are", "as they were read"])
@pytest.mark.parametrize("flood", ["reads", "replacements"])
async def test_asking_for_what_was_never_cached_leaves_the_tokens_of_what_is(
    written: str, flood: str
) -> None:
    store = MemoryStore(max_cached=50)
    for number in range(50):
        seen = None
        if written == "as they were read":
            _, seen = await store.read(f"c:{number}", own(number), now=1000.0)
        await store.write(
            f"c:{number}", b"value", tokens=own(number), seen=seen, ttl=60.0, now=1000.0
        )
    for number in range(5000):  # ids that do not exist, each asked for once
        if flood == "reads":
            await store.read(f"c:nobody-{number}", own(f"nobody-{number}"), now=1000.0)
        else:
            await store.replace(f"t:nobody-{number}")
    assert await fresh(store, 50) == 50


async def test_a_token_that_values_were_written_under_stays_put_when_it_is_replaced() -> None:
    store = MemoryStore(max_cached=50)
    await store.write("c:0", b"value", tokens=own(0), seen=None, ttl=60.0, now=1000.0)
    await store.replace("t:0")  # an invalidation, which values will be written under next
    _, replaced = await store.read("c:0", own(0), now=1000.0)
    for number in range(5000):
        await store.read(f"c:nobody-{number}", own(f"nobody-{number}"), now=1000.0)
    _, later = await store.read("c:0", own(0), now=1000.0)
    assert later == replaced


async def test_a_full_store_has_room_for_two_tokens_of_its_own_for_every_value() -> None:
    store = MemoryStore(max_cached=200)
    for number in range(200):
        await store.write(
            f"c:{number}", b"value", tokens=own(number), seen=None, ttl=60.0, now=1000.0
        )
    assert await fresh(store, 200) == 200


async def test_a_value_in_use_keeps_its_tokens_when_room_for_tokens_runs_out() -> None:
    store = MemoryStore(max_cached=100)
    await store.write("c:hot", b"value", tokens=own("hot"), seen=None, ttl=60.0, now=1000.0)
    for number in range(300):  # each leaves two tokens behind, which is more than there is room for
        await store.write(
            f"c:{number}", b"value", tokens=own(number), seen=None, ttl=60.0, now=1000.0
        )
        await store.read("c:hot", own("hot"), now=1000.0)
    entry, current = await store.read("c:hot", own("hot"), now=1000.0)
    assert entry is not None
    assert entry.tokens == current
    _, first = await store.read("c:0", own(0), now=1000.0)  # long unused, and dropped
    assert await fresh(store, 1) == 0
    assert first[0] == current[0]  # the token they share was in use all along


async def test_a_sweep_of_a_great_many_values_lets_other_work_go_on() -> None:
    store = MemoryStore(max_cached=5000)
    for number in range(5000):
        await store.write(f"c:{number}", b"value", tokens=["t"], seen=None, ttl=60.0, now=1000.0)
    turns = 0

    async def other_work() -> None:
        nonlocal turns
        while True:
            turns += 1
            await asyncio.sleep(0)

    working = asyncio.create_task(other_work())
    try:
        assert await store.sweep("c:") == 5000
    finally:
        working.cancel()
    assert turns >= 5  # the sweep stopped for breath every thousand values


async def test_a_sweep_takes_what_was_there_when_it_began() -> None:
    store = MemoryStore(max_cached=5000)
    for number in range(3000):
        await store.write(f"c:{number}", b"value", tokens=["t"], seen=None, ttl=60.0, now=1000.0)

    async def meanwhile() -> None:
        await store.remove("c:2999")  # gone before the sweep reaches it: not counted
        await store.write("c:new", b"value", tokens=["t"], seen=None, ttl=60.0, now=1000.0)

    changing = asyncio.create_task(meanwhile())
    assert await store.sweep("c:") == 2999
    await changing
    assert await held(store, "c:new") == ["c:new"]


async def test_a_cache_that_is_full_does_not_push_a_limiters_counts_out() -> None:
    store = MemoryStore(max_entries=10, max_cached=2)
    bucket = Bucket("bucket", FixedWindow(), Rate(2, 60.0))
    await store.apply([bucket], cost=1, force=False, now=1000.0)
    for number in range(50):
        await store.write(f"c:{number}", b"value", tokens=["t"], seen=None, ttl=60.0, now=1000.0)
    [decision] = await store.apply([bucket], cost=1, force=False, now=1000.0)
    assert decision.remaining == 0  # the first count was still there
    assert len(store) == 1  # and the store's length is still its buckets


async def test_a_limiter_that_is_full_does_not_push_cached_values_out() -> None:
    store = MemoryStore(max_entries=2, max_cached=10)
    await store.write("c:a", b"value", tokens=["t"], seen=None, ttl=60.0, now=1000.0)
    for number in range(50):
        bucket = Bucket(f"bucket:{number}", FixedWindow(), Rate(2, 60.0))
        await store.apply([bucket], cost=1, force=False, now=1000.0)
    assert await held(store, "c:a") == ["c:a"]


def test_the_bound_on_cached_values_has_to_be_at_least_one() -> None:
    with pytest.raises(ValueError, match="max_cached must be at least 1"):
        MemoryStore(max_cached=0)
