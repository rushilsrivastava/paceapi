"""The memory store, as a cache keeps values in it."""

import pytest

from paceapi.ratelimit.algorithms import FixedWindow
from paceapi.rates import Rate
from paceapi.stores.limiting import Bucket
from paceapi.stores.memory import MemoryStore
from tests.stores.cache_conformance import CacheStoreContract

pytestmark = pytest.mark.anyio


class TestMemoryStore(CacheStoreContract):
    @pytest.fixture
    def store(self) -> MemoryStore:
        return MemoryStore()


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
    assert await store.sweep("a", limit=10) == 0  # nothing was left to remove


async def test_tokens_are_bounded_too_and_one_that_is_dropped_comes_back_new() -> None:
    store = MemoryStore(max_cached=1)
    _, (first,) = await store.read("a", ["t:0"], now=1000.0)
    for number in range(1, 200):  # far more tokens than a store this small keeps
        await store.read("a", [f"t:{number}"], now=1000.0)
    _, (again,) = await store.read("a", ["t:0"], now=1000.0)
    assert again != first  # so whatever was written under the old one reads as stale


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
