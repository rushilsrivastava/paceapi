"""The Memcached store, against a real Memcached server."""

import asyncio
import logging
import random
import time
from collections.abc import Sequence
from typing import TYPE_CHECKING, cast

import emcache
import pytest

from paceapi import Limiter
from paceapi.ratelimit.algorithms import FixedWindow, SlidingWindow, TokenBucket
from paceapi.rates import Rate
from paceapi.stores._memcached_ops import MemcachedLimiter, encode_key
from paceapi.stores.limiting import Algorithm, Bucket, LimiterStore
from paceapi.stores.memcached import MemcachedStore
from tests.stores.conformance import FW, LimiterStoreContract, Probe
from tests.stores.servers import Pauses, Prefixed
from tests.stores.test_memcached_client import DummyClient

if TYPE_CHECKING:
    from paceapi.stores._memcached_ops import MemcachedBackend

pytestmark = pytest.mark.anyio

TB = TokenBucket()


class TestMemcachedStore(LimiterStoreContract):
    @pytest.fixture
    def store(self, memcached_client: emcache.Client, prefix: str) -> LimiterStore:
        return Prefixed(MemcachedStore(memcached_client), prefix)


@pytest.fixture
def store(memcached_client: emcache.Client, prefix: str) -> Prefixed:
    return Prefixed(MemcachedStore(memcached_client), prefix)


async def test_nothing_to_count_against_is_nothing_to_do(store: Prefixed) -> None:
    assert await store.apply([], cost=1, force=False, now=None) == []


async def test_multi_bucket_apply_requires_a_shared_hash_tag(
    memcached_client: emcache.Client,
) -> None:
    store = MemcachedStore(memcached_client)
    apart = [Bucket("a", FW, Rate(2, 60.0)), Bucket("b", FW, Rate(5, 60.0))]
    with pytest.raises(ValueError, match="hash_tag"):
        await store.apply(apart, cost=1, force=False, now=0.0)


async def test_a_single_bucket_without_a_hash_tag_and_unsafe_or_long_keys_work(
    memcached_client: emcache.Client, prefix: str
) -> None:
    store = MemcachedStore(memcached_client)
    for raw in (
        f"{prefix}:plain",
        f"{prefix}:key with spaces\tand\nnewlines",
        f"{prefix}:café-☕",
        f"{prefix}:" + "x" * 300,
    ):
        bucket = Bucket(raw, FW, Rate(2, 60.0))
        taken = [(await store.apply([bucket], cost=1, force=False, now=0.0))[0] for _ in range(3)]
        assert [decision.allowed for decision in taken] == [True, True, False]


async def test_state_with_nothing_left_to_remember_clears_the_key(
    store: Prefixed,
) -> None:
    rate = Rate(1, 60.0)
    # Zero TTL when nothing is stored leaves nothing behind.
    await store.apply([Bucket("k", Probe(keep=0.0), rate)], cost=1, force=False, now=None)
    await store.apply([Bucket("k", Probe(keep=5.0), rate)], cost=1, force=False, now=None)
    await store.apply([Bucket("k", Probe(keep=0.0), rate)], cost=1, force=False, now=None)
    (after,) = await store.apply(
        [Bucket("k", Probe(keep=5.0), rate)], cost=1, force=False, now=None
    )
    assert after.remaining == 0


@pytest.mark.parametrize(
    "foreign",
    [
        b"",
        b"not json at all",
        b"\xff\xfe",
        b"[]",
        b'{"v": 99, "b": {}}',
        b'{"v": 1, "b": "wrong"}',
    ],
)
async def test_a_value_paceapi_did_not_write_is_treated_as_nothing(
    foreign: bytes,
    store: Prefixed,
    memcached_client: emcache.Client,
    prefix: str,
) -> None:
    await memcached_client.set(encode_key("b", f"{{{prefix}}}"), foreign, exptime=60)
    (decision,) = await store.apply([Bucket("k", FW, Rate(2, 60.0))], cost=1, force=False, now=0.0)
    assert (decision.allowed, decision.remaining) == (True, 1)


@pytest.mark.parametrize(
    "algorithm",
    [FixedWindow(), SlidingWindow(), TokenBucket()],
    ids=lambda algorithm: algorithm.name,
)
async def test_every_built_in_algorithm_works_in_memcached(
    algorithm: Algorithm, store: Prefixed
) -> None:
    buckets = [Bucket(name, algorithm, Rate(2, 60.0)) for name in ("a", "b")]
    first = await store.apply(buckets, cost=1, force=False, now=None)
    second = await store.apply(buckets, cost=1, force=False, now=None)
    third = await store.apply(buckets, cost=1, force=False, now=None)
    assert all(d.allowed for d in first)
    assert all(d.allowed for d in second)
    assert not any(d.allowed for d in third)


async def test_several_rates_and_two_limiters_share_counts_in_memcached(
    memcached_client: emcache.Client, prefix: str
) -> None:
    here = Limiter(MemcachedStore(memcached_client), prefix=prefix, on_store_error="raise")
    there = Limiter(MemcachedStore(memcached_client), prefix=prefix, on_store_error="raise")
    taken = [
        await limiter.hit("user:1", "2/hour", "5/day", scope="GET /items")
        for limiter in (here, there, here)
    ]
    assert [decision.allowed for decision in taken] == [True, True, False]
    assert taken[-1].rate.limit == 2


async def test_ttls_past_thirty_days_and_past_a_century_work(store: Prefixed) -> None:
    # Memcached interprets exptime > 30 days as a Unix timestamp (32-bit unsigned).
    yearly = Bucket("year", FW, Rate(2, 365 * 86400.0))
    taken = [(await store.apply([yearly], cost=1, force=False, now=None))[0] for _ in range(3)]
    assert [d.allowed for d in taken] == [True, True, False]

    huge = Bucket("huge", TB, Rate(100, 60.0))
    for _ in range(2):
        (forced,) = await store.apply([huge], cost=2**53, force=True, now=None)
        assert not forced.allowed
    (after,) = await store.apply([huge], cost=1, force=False, now=None)
    assert not after.allowed


class _RecordingExptimeMemcached:
    """Delegates to real Memcached while recording exptimes passed to add/cas."""

    def __init__(self, real: "MemcachedBackend") -> None:
        self._real = real
        self.exptimes: list[int] = []

    async def get(self, key: bytes) -> bytes | None:
        return await self._real.get(key)

    async def gets(self, key: bytes) -> tuple[bytes, int] | None:
        return await self._real.gets(key)

    async def gets_many(self, keys: Sequence[bytes]) -> dict[bytes, tuple[bytes, int]]:
        return await self._real.gets_many(keys)

    async def set(self, key: bytes, value: bytes, exptime: int) -> None:
        await self._real.set(key, value, exptime)

    async def add(self, key: bytes, value: bytes, exptime: int) -> bool:
        self.exptimes.append(exptime)
        return await self._real.add(key, value, exptime)

    async def cas(self, key: bytes, value: bytes, cas_token: int, exptime: int) -> bool:
        self.exptimes.append(exptime)
        return await self._real.cas(key, value, cas_token, exptime)

    async def delete(self, key: bytes) -> None:
        await self._real.delete(key)


async def test_host_clock_limiter_adds_a_one_second_margin_to_exptime(
    memcached_client: emcache.Client, prefix: str
) -> None:
    real_store = MemcachedStore(memcached_client)
    real_backend = cast("MemcachedBackend", vars(real_store)["_backend"])
    recording = _RecordingExptimeMemcached(real_backend)
    limiter = MemcachedLimiter(recording)

    # Host-clock mode (`now=None`) adds 1 second so Memcached's 1s clock tick cannot expire early.
    await limiter.apply(
        [Bucket(f"{{{prefix}:host}}:k", Probe(keep=5.0), Rate(2, 60.0))],
        cost=1,
        force=False,
        now=None,
    )
    assert recording.exptimes[-1] == 6

    # Explicit-clock mode (`now=...`) keeps the 60s grace unchanged.
    await limiter.apply(
        [Bucket(f"{{{prefix}:own}}:k", Probe(keep=5.0), Rate(2, 60.0))],
        cost=1,
        force=False,
        now=0.0,
    )
    assert recording.exptimes[-1] == 65


class _AlwaysRacingMemcached:
    """Delegates to the real Memcached backend while failing the first N writes."""

    def __init__(self, real: "MemcachedBackend", fail_writes: int) -> None:
        self._real = real
        self.fail_writes = fail_writes
        self.attempts = 0

    async def get(self, key: bytes) -> bytes | None:
        return await self._real.get(key)

    async def gets(self, key: bytes) -> tuple[bytes, int] | None:
        return await self._real.gets(key)

    async def gets_many(self, keys: Sequence[bytes]) -> dict[bytes, tuple[bytes, int]]:
        return await self._real.gets_many(keys)

    async def set(self, key: bytes, value: bytes, exptime: int) -> None:
        await self._real.set(key, value, exptime)

    async def add(self, key: bytes, value: bytes, exptime: int) -> bool:
        self.attempts += 1
        if self.fail_writes > 0:
            self.fail_writes -= 1
            return False
        return await self._real.add(key, value, exptime)

    async def cas(self, key: bytes, value: bytes, cas_token: int, exptime: int) -> bool:
        self.attempts += 1
        if self.fail_writes > 0:
            self.fail_writes -= 1
            return False
        return await self._real.cas(key, value, cas_token, exptime)

    async def delete(self, key: bytes) -> None:
        await self._real.delete(key)


async def test_each_lost_race_may_be_waited_out_for_twice_as_long_as_the_last(
    memcached_client: emcache.Client, prefix: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    pauses = Pauses(longest=False)
    monkeypatch.setattr(random, "uniform", pauses)
    backend = cast("MemcachedBackend", vars(MemcachedStore(memcached_client))["_backend"])
    racing = _AlwaysRacingMemcached(backend, fail_writes=8)
    probe = Bucket(f"{{{prefix}}}:slow", FW, Rate(1, 60.0))
    (decision,) = await MemcachedLimiter(racing).apply([probe], cost=1, force=False, now=0.0)
    assert decision.allowed
    assert racing.attempts == 9
    assert pauses.bounds == [0.002, 0.004, 0.008, 0.016, 0.032, 0.064, 0.064, 0.064]


async def test_a_key_that_keeps_changing_is_over_the_limit_before_a_limiter_gives_its_store_up(
    memcached_client: emcache.Client, prefix: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The worst case: every write loses, and every pause is as long as it may be. A
    # limiter waits 1 second for its store, and then lets the request through uncounted.
    monkeypatch.setattr(random, "uniform", Pauses(longest=True))
    backend = cast("MemcachedBackend", vars(MemcachedStore(memcached_client))["_backend"])
    stuck = _AlwaysRacingMemcached(backend, fail_writes=10_000)
    limiter = Limiter(MemcachedLimiter(stuck), prefix=prefix)
    began = time.monotonic()
    decision = await limiter.hit("caller", "5/minute")
    assert not decision.allowed
    assert 0.5 <= time.monotonic() - began < 1.0


async def test_cross_process_races_retry_and_exhaustion_fails_closed(
    memcached_client: emcache.Client,
    prefix: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    one = Prefixed(MemcachedStore(memcached_client), prefix)
    other = Prefixed(MemcachedStore(memcached_client), prefix)
    bucket = Bucket("race", FW, Rate(10, 60.0))
    results = await asyncio.gather(
        *(one.apply([bucket], cost=1, force=False, now=0.0) for _ in range(15)),
        *(other.apply([bucket], cost=1, force=False, now=0.0) for _ in range(15)),
    )
    assert sum(decisions[0].allowed for decisions in results) == 10

    real_store = MemcachedStore(memcached_client)
    real_backend = cast("MemcachedBackend", vars(real_store)["_backend"])
    stuck = _AlwaysRacingMemcached(real_backend, fail_writes=10_000)
    limiter_stuck = MemcachedLimiter(stuck)
    probe = Bucket(f"{{{prefix}}}:stuck", Probe(keep=60.0), Rate(1, 60.0))
    with caplog.at_level(logging.INFO, logger="paceapi"):
        for _ in range(2):
            (denied,) = await limiter_stuck.apply([probe], cost=1, force=False, now=0.0)
            assert not denied.allowed
            assert denied.retry_after >= 1.0
    assert [record.levelname for record in caplog.records] == ["WARNING"]
    assert "answered as over the limit" in caplog.records[0].getMessage()

    forced_racing = _AlwaysRacingMemcached(real_backend, fail_writes=35)
    limiter_forced = MemcachedLimiter(forced_racing)
    (forced_ok,) = await limiter_forced.apply([probe], cost=1, force=True, now=0.0)
    assert forced_ok.allowed
    assert forced_racing.attempts == 36


async def test_cas_not_found_and_storage_errors_are_distinguished(
    memcached_client: emcache.Client, prefix: str
) -> None:
    # CAS against a missing key returns False (lost race / expired).
    store = MemcachedStore(memcached_client)
    backend = cast("MemcachedBackend", vars(store)["_backend"])
    assert await backend.cas(f"b:{prefix}:missing".encode(), b"v", 12345, 60) is False

    # A non-NOT_FOUND StorageCommandError (such as out of memory) propagates.
    class FailingCas(DummyClient):
        async def cas(self, key: bytes, value: bytes, cas: int, *, exptime: int = 0) -> None:
            msg = "Command finished with error, response returned b'SERVER_ERROR out of memory'"
            raise emcache.StorageCommandError(msg)

    failing_store = MemcachedStore(cast("emcache.Client", FailingCas()))
    failing = cast("MemcachedBackend", vars(failing_store)["_backend"])
    with pytest.raises(emcache.StorageCommandError, match="out of memory"):
        await failing.cas(b"k", b"v", 1, 60)


async def test_turn_queues_same_group_without_holding_up_another_group(
    memcached_client: emcache.Client, prefix: str
) -> None:
    store = MemcachedStore(memcached_client)
    hot = Bucket(f"{{{prefix}:hot}}:a", FW, Rate(5, 60.0))
    other = Bucket(f"{{{prefix}:other}}:a", FW, Rate(5, 60.0))
    async with store.turn([hot]) as ready:
        waiting = asyncio.ensure_future(store.apply([hot], cost=1, force=False, now=0.0))
        (elsewhere,) = await asyncio.wait_for(
            store.apply([other], cost=1, force=False, now=0.0), timeout=5
        )
        await asyncio.sleep(0.05)
        assert elsewhere.remaining == 4
        assert not waiting.done()
        (mine,) = await ready.apply([hot], cost=1, force=False, now=0.0)
        assert mine.remaining == 4
    (after,) = await asyncio.wait_for(waiting, timeout=5)
    assert after.remaining == 3
    async with store.turn([]) as ready_empty:
        assert await ready_empty.apply([], cost=1, force=False, now=0.0) == []
