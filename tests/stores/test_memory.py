"""The in-memory store."""

import pytest

from paceapi.rates import Rate
from paceapi.stores.limiting import Bucket, LimiterStore
from paceapi.stores.memory import MemoryStore
from tests.stores.conformance import FW, LimiterStoreContract


class TestMemoryStore(LimiterStoreContract):
    @pytest.fixture
    def store(self) -> LimiterStore:
        return MemoryStore()

    async def test_the_oldest_keys_are_dropped_beyond_max_entries(self) -> None:
        store, rate = MemoryStore(max_entries=2), Rate(5, 60.0)
        for key in ("a", "b", "c"):
            await store.apply([Bucket(key, FW, rate)], cost=1, force=False, now=0.0)
        assert len(store) == 2
        (again,) = await store.apply([Bucket("a", FW, rate)], cost=1, force=False, now=0.0)
        assert again.remaining == 4  # "a" was forgotten, so this is its first step again

    async def test_writing_a_key_again_makes_it_the_newest(self) -> None:
        store, rate = MemoryStore(max_entries=2), Rate(5, 60.0)
        for key in ("a", "b", "a", "c"):
            await store.apply([Bucket(key, FW, rate)], cost=1, force=False, now=0.0)
        (kept,) = await store.apply([Bucket("a", FW, rate)], cost=0, force=False, now=0.0)
        assert kept.remaining == 3  # "b" was the oldest, so "a" kept both of its steps

    async def test_expired_entries_do_not_accumulate(self) -> None:
        store, bucket = MemoryStore(), Bucket("k", FW, Rate(1, 10.0))
        await store.apply([bucket], cost=1, force=False, now=0.0)
        assert len(store) == 1
        await store.apply([bucket], cost=0, force=False, now=20.0)
        assert len(store) == 0

    def test_max_entries_must_leave_room_for_something(self) -> None:
        with pytest.raises(ValueError, match="max_entries"):
            MemoryStore(max_entries=0)

    async def test_expired_entries_are_dropped_before_live_ones(self) -> None:
        store = MemoryStore(max_entries=3)
        daily = Bucket("daily", FW, Rate(1, 86400.0))
        await store.apply([daily], cost=1, force=False, now=0.0)
        for index, now in enumerate((1.0, 3.0, 5.0)):  # each has expired by the next write
            short = Bucket(f"short{index}", FW, Rate(5, 1.0))
            await store.apply([short], cost=1, force=False, now=now)
        (again,) = await store.apply([daily], cost=1, force=False, now=6.0)
        assert not again.allowed  # the day's one request is still on record

    async def test_expired_entries_of_other_keys_are_cleared_as_time_passes(self) -> None:
        store, rate = MemoryStore(), Rate(1, 10.0)
        await store.apply([Bucket("a", FW, rate)], cost=1, force=False, now=0.0)
        await store.apply([Bucket("b", FW, rate)], cost=1, force=False, now=20.0)
        assert len(store) == 1

    async def test_rewriting_one_key_many_times_stays_correct(self) -> None:
        store, bucket = MemoryStore(), Bucket("hot", FW, Rate(100_000, 86400.0))
        for index in range(500):
            await store.apply([bucket], cost=1, force=False, now=float(index))
        assert len(store) == 1
        (peek,) = await store.apply([bucket], cost=0, force=False, now=500.0)
        assert peek.remaining == 100_000 - 500
