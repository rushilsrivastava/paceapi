"""The Memcached store, as a cache keeps values in it, against a real Memcached server."""

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING, cast

import emcache
import pytest

from paceapi.stores._memcached_ops import MemcachedCache, encode_key
from paceapi.stores.caching import CacheStore, Entry, LockingStore
from paceapi.stores.memcached import MemcachedStore
from tests.stores.cache_conformance import CacheStoreContract
from tests.stores.lock_conformance import LockingStoreContract

if TYPE_CHECKING:
    from paceapi.stores._memcached_ops import MemcachedBackend

pytestmark = pytest.mark.anyio


class PrefixedMemcachedCache:
    """A Memcached cache store isolated by test prefix."""

    def __init__(self, inner: MemcachedStore, prefix: str, client: emcache.Client) -> None:
        self._inner = inner
        self._prefix = prefix
        self._client = client

    def key(self, name: str) -> str:
        return f"{self._prefix}:{name}"

    async def forget(self, token: str) -> None:
        from paceapi.stores._memcached_ops import encode_key  # noqa: PLC0415

        await self._client.delete(encode_key("t", self.key(token)))

    async def read(
        self, key: str, tokens: Sequence[str], *, now: float | None
    ) -> tuple[Entry | None, tuple[str, ...]]:
        return await self._inner.read(self.key(key), [self.key(t) for t in tokens], now=now)

    async def write(  # noqa: PLR0913 - mirrors CacheStore.write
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
        return await self._inner.write(
            self.key(key),
            value,
            tokens=[self.key(t) for t in tokens],
            seen=seen,
            ttl=ttl,
            now=now,
            renew=None if renew is None else self.key(renew),
        )

    async def remove(self, key: str, *, renew: str | None = None) -> None:
        await self._inner.remove(self.key(key), renew=None if renew is None else self.key(renew))

    async def replace(self, token: str) -> None:
        await self._inner.replace(self.key(token))


class PrefixedMemcachedLocks:
    def __init__(self, inner: MemcachedStore, prefix: str) -> None:
        self._inner = inner
        self._prefix = prefix

    async def acquire(self, name: str, *, ttl: float) -> str | None:
        return await self._inner.acquire(f"{self._prefix}:{name}", ttl=ttl)

    async def release(self, name: str, held: str) -> None:
        await self._inner.release(f"{self._prefix}:{name}", held)


class TestMemcachedStoreCache(CacheStoreContract):
    @pytest.fixture
    def store(self, memcached_client: emcache.Client, prefix: str) -> CacheStore:
        return PrefixedMemcachedCache(MemcachedStore(memcached_client), prefix, memcached_client)

    async def forget(self, store: CacheStore, token: str) -> None:
        await cast("PrefixedMemcachedCache", store).forget(token)


class TestMemcachedStoreLocks(LockingStoreContract):
    @pytest.fixture
    def locks(self, memcached_client: emcache.Client, prefix: str) -> LockingStore:
        return PrefixedMemcachedLocks(MemcachedStore(memcached_client), prefix)


async def test_memcached_store_has_no_sweep(memcached_client: emcache.Client) -> None:
    store = MemcachedStore(memcached_client)
    assert not hasattr(store, "sweep")
    assert not hasattr(store, "sweep_if")


async def test_binary_values_and_corrupt_entries_and_tokens_are_handled(
    memcached_client: emcache.Client, prefix: str
) -> None:
    from paceapi.stores._memcached_ops import encode_key  # noqa: PLC0415

    store = MemcachedStore(memcached_client)
    key, token = f"{prefix}:c:bin", f"{prefix}:t:bin"
    raw = b"\x80\x04\x00\xff\n\tbinary"
    assert await store.write(key, raw, tokens=[token], seen=None, ttl=60.0, now=None)
    entry, _ = await store.read(key, [token], now=None)
    assert entry is not None
    assert entry.value == raw

    # Corrupt cache entry values read as None.
    for bad in (
        b"",
        b"p2\n9999999999\ntok\nval",
        b"p1\nnot-a-float\ntok\nval",
        b"p1\n1\n\xff\nval",
    ):
        await memcached_client.set(encode_key("c", key), bad, exptime=60)
        entry, _ = await store.read(key, [token], now=None)
        assert entry is None

    # Corrupt or already-expired token values are rotated cleanly.
    for bad_tok in (
        b"",
        b"badformat",
        b"abc not-a-float",
        b"\xff\xfe",
        f"old {time.time() - 10:.6f}".encode(),
    ):
        await memcached_client.set(encode_key("t", token), bad_tok, exptime=60)
        _, (current,) = await store.read(key, [token], now=None)
        assert current
        assert current != "old"


async def test_tokens_outlive_values_and_shorter_writes_never_shorten_them(
    memcached_client: emcache.Client, prefix: str
) -> None:
    from paceapi.stores._memcached_ops import encode_key  # noqa: PLC0415

    store = MemcachedStore(memcached_client, token_ttl=30.0)
    token = f"{prefix}:t:life"
    # First write creates the token and extends it past the 3600s value TTL.
    await store.write(f"{prefix}:c:a", b"v", tokens=[token], seen=None, ttl=3600.0, now=None)
    item = await memcached_client.get(encode_key("t", token))
    assert item is not None
    first_exp = float(item.value.decode().split()[1])
    assert first_exp > time.time() + 3500.0

    # Writing a shorter-lived value never shortens the token's recorded expiry.
    await store.write(f"{prefix}:c:b", b"v", tokens=[token], seen=None, ttl=1.0, now=None)
    item_after = await memcached_client.get(encode_key("t", token))
    assert item_after is not None
    assert float(item_after.value.decode().split()[1]) == pytest.approx(first_exp)

    # Reading an existing token and then writing a longer TTL extends via the existing CAS.
    _, saw = await store.read(f"{prefix}:c:c", [token], now=None)
    await store.write(f"{prefix}:c:c", b"v", tokens=[token], seen=saw, ttl=7200.0, now=None)
    item_longer = await memcached_client.get(encode_key("t", token))
    assert item_longer is not None
    assert float(item_longer.value.decode().split()[1]) > time.time() + 7100.0


async def test_concurrent_reads_creating_the_same_token_agree_on_one_value(
    memcached_client: emcache.Client, prefix: str
) -> None:
    store = MemcachedStore(memcached_client)
    results = await asyncio.gather(
        *(store.read(f"{prefix}:c:a", [f"{prefix}:t:shared"], now=1000.0) for _ in range(25))
    )
    tokens = {tok for _, (tok,) in results}
    assert len(tokens) == 1


async def test_no_tokens_needed_for_read_or_write(
    memcached_client: emcache.Client, prefix: str
) -> None:
    store = MemcachedStore(memcached_client)
    assert await store.write(f"{prefix}:c:empty", b"v", tokens=[], seen=None, ttl=60.0, now=1000.0)
    entry, tokens = await store.read(f"{prefix}:c:empty", [], now=1000.0)
    assert entry is not None
    assert entry.value == b"v"
    assert entry.tokens == ()
    assert tokens == ()


async def test_concurrent_lock_acquisitions_yield_at_most_one_holder(
    memcached_client: emcache.Client, prefix: str
) -> None:
    store = MemcachedStore(memcached_client)
    lock_key = f"{prefix}:lock:race"
    results = await asyncio.gather(*(store.acquire(lock_key, ttl=30.0) for _ in range(20)))
    holders = [proof for proof in results if proof is not None]
    assert len(holders) == 1
    await store.release(lock_key, holders[0])
    # Re-acquiring after release (over the 1s empty tombstone) also allows only one holder.
    results2 = await asyncio.gather(*(store.acquire(lock_key, ttl=30.0) for _ in range(20)))
    holders2 = [proof for proof in results2 if proof is not None]
    assert len(holders2) == 1
    await store.release(lock_key, holders2[0])


class _InterleavingMemcached:
    """Delegates to real Memcached while injecting one exact concurrent event."""

    def __init__(
        self,
        real: "MemcachedBackend",
        *,
        vanish_after_add: bool = False,
        mutate_on_gets: str = "",
    ) -> None:
        self._real = real
        self._vanish_after_add = vanish_after_add
        self._mutate_on_gets = mutate_on_gets
        self._fired = False

    async def get(self, key: bytes) -> bytes | None:
        return await self._real.get(key)

    async def gets(self, key: bytes) -> tuple[bytes, int] | None:
        if not self._fired:
            if self._vanish_after_add or self._mutate_on_gets == "delete":
                self._fired = True
                await self._real.delete(key)
            elif self._mutate_on_gets == "rotate":
                self._fired = True
                await self._real.set(key, f"other {time.time() + 9999:.6f}".encode(), 300)
        return await self._real.gets(key)

    async def gets_many(self, keys: Sequence[bytes]) -> dict[bytes, tuple[bytes, int]]:
        return await self._real.gets_many(keys)

    async def set(self, key: bytes, value: bytes, exptime: int) -> None:
        await self._real.set(key, value, exptime)

    async def add(self, key: bytes, value: bytes, exptime: int) -> bool:
        return await self._real.add(key, value, exptime)

    async def cas(self, key: bytes, value: bytes, cas_token: int, exptime: int) -> bool:
        return await self._real.cas(key, value, cas_token, exptime)

    async def delete(self, key: bytes) -> None:
        await self._real.delete(key)


class _LoseFirstCas(_InterleavingMemcached):
    async def cas(self, key: bytes, value: bytes, cas_token: int, exptime: int) -> bool:
        await self._real.set(key, f"winner {time.time() + 300:.6f}".encode(), 300)
        return await self._real.cas(key, value, cas_token, exptime)


class _MissInitialBatch(_InterleavingMemcached):
    async def gets_many(self, keys: Sequence[bytes]) -> dict[bytes, tuple[bytes, int]]:
        return {}


async def test_cache_and_lock_races_leave_tokens_and_locks_consistent(
    memcached_client: emcache.Client, prefix: str
) -> None:
    real_store = MemcachedStore(memcached_client, token_ttl=30.0)
    real = cast("MemcachedBackend", vars(real_store)["_backend"])

    # 1. Lock expires between add() failing and gets(): retries add() and acquires it.
    lock_key = f"{prefix}:lock:vanish"
    await real.set(encode_key("l", lock_key), f"old {time.time() + 30:.6f}".encode(), 30)
    cache_vanish = MemcachedCache(_InterleavingMemcached(real, vanish_after_add=True), 30.0)
    proof = await cache_vanish.acquire(lock_key, 30.0)
    assert proof is not None
    await cache_vanish.release(lock_key, proof)

    # 2. Expired token whose CAS rotation loses a race reads the winner's token instead.
    tok_key = f"{prefix}:t:race-rot"
    await real.set(encode_key("t", tok_key), f"expired {time.time() - 10:.6f}".encode(), 60)
    _, (winner,) = await MemcachedCache(_LoseFirstCas(real), 30.0).read(
        f"{prefix}:c:r", [tok_key], None
    )
    assert winner == "winner"

    # 3. Token appears before add(), then vanishes or is corrupt before gets(): falls back to set().
    tok_v3 = f"{prefix}:t:vanish3"
    await real.set(encode_key("t", tok_v3), b"bad", 60)
    _, (created,) = await MemcachedCache(_MissInitialBatch(real, vanish_after_add=True), 30.0).read(
        f"{prefix}:c:v3", [tok_v3], None
    )
    assert created

    tok_v4 = f"{prefix}:t:vanish4"
    await real.set(encode_key("t", tok_v4), b"bad", 60)
    _, (created4,) = await MemcachedCache(_MissInitialBatch(real), 30.0).read(
        f"{prefix}:c:v4", [tok_v4], None
    )
    assert created4

    # 4. Token evicted or rotated before _extend_token runs: does not clobber it.
    tok_del = f"{prefix}:t:ext-del"
    cache_del = MemcachedCache(_InterleavingMemcached(real, mutate_on_gets="delete"), 30.0)
    assert await cache_del.write(
        f"{prefix}:c:ext1", b"v", tokens=[tok_del], seen=None, ttl=3600.0, now=None, renew=None
    )
    assert await real.get(encode_key("t", tok_del)) is None

    tok_rot = f"{prefix}:t:ext-rot"
    cache_rot = MemcachedCache(_InterleavingMemcached(real, mutate_on_gets="rotate"), 30.0)
    assert await cache_rot.write(
        f"{prefix}:c:ext2", b"v", tokens=[tok_rot], seen=None, ttl=3600.0, now=None, renew=None
    )
    kept = await real.get(encode_key("t", tok_rot))
    assert kept is not None
    assert kept.startswith(b"other ")


class _InterleaveBeforeStore(_InterleavingMemcached):
    """Runs an async callback right before the first cache write (`add`, `cas`, or `set`)."""

    def __init__(
        self,
        real: "MemcachedBackend",
        *,
        on_store: Callable[[], Awaitable[None]] | None,
        always_fail: bool = False,
    ) -> None:
        super().__init__(real)
        self._on_store = on_store
        self._always_fail = always_fail

    async def _trigger(self) -> None:
        if not self._fired and self._on_store is not None:
            self._fired = True
            await self._on_store()

    async def set(self, key: bytes, value: bytes, exptime: int) -> None:
        await self._trigger()
        await self._real.set(key, value, exptime)

    async def add(self, key: bytes, value: bytes, exptime: int) -> bool:
        await self._trigger()
        if self._always_fail:
            return False
        return await self._real.add(key, value, exptime)

    async def cas(self, key: bytes, value: bytes, cas_token: int, exptime: int) -> bool:
        await self._trigger()
        if self._always_fail:
            return False
        return await self._real.cas(key, value, cas_token, exptime)


async def test_stale_writer_cannot_overwrite_a_newer_value_after_token_rotation(
    memcached_client: emcache.Client, prefix: str
) -> None:
    store = MemcachedStore(memcached_client, token_ttl=30.0)
    real = cast("MemcachedBackend", vars(store)["_backend"])

    # 1. Key starts absent: writer 1 sees token A, then writer 2 rotates token and stores "fresh".
    key1, tok1 = f"{prefix}:c:cas-absent", f"{prefix}:t:cas-absent"
    _, seen1 = await store.read(key1, [tok1], now=None)

    async def write_fresh_1() -> None:
        await store.write(key1, b"fresh", tokens=[tok1], seen=None, ttl=60.0, now=None, renew=tok1)

    raced1 = MemcachedCache(_InterleaveBeforeStore(real, on_store=write_fresh_1), 30.0)
    assert not await raced1.write(
        key1, b"stale", tokens=[tok1], seen=seen1, ttl=60.0, now=None, renew=None
    )
    entry1, current1 = await store.read(key1, [tok1], now=None)
    assert entry1 is not None
    assert entry1.value == b"fresh"
    assert entry1.tokens == current1

    # 2. Key already exists: writer 1 sees token A, then writer 2 rotates token and stores "fresh".
    key2, tok2 = f"{prefix}:c:cas-present", f"{prefix}:t:cas-present"
    await store.write(key2, b"old", tokens=[tok2], seen=None, ttl=60.0, now=None)
    _, seen2 = await store.read(key2, [tok2], now=None)

    async def write_fresh_2() -> None:
        await store.write(key2, b"fresh", tokens=[tok2], seen=None, ttl=60.0, now=None, renew=tok2)

    raced2 = MemcachedCache(_InterleaveBeforeStore(real, on_store=write_fresh_2), 30.0)
    assert not await raced2.write(
        key2, b"stale", tokens=[tok2], seen=seen2, ttl=60.0, now=None, renew=None
    )
    entry2, current2 = await store.read(key2, [tok2], now=None)
    assert entry2 is not None
    assert entry2.value == b"fresh"
    assert entry2.tokens == current2

    # 3. Uncontended ttl=0 under matching seen clears an existing key or succeeds if absent;
    #    a raced ttl=0 after token rotation + fresh write does not delete the newer value.
    key3, tok3 = f"{prefix}:c:cas-zero", f"{prefix}:t:cas-zero"
    _, seen3 = await store.read(key3, [tok3], now=None)
    assert await store.write(key3, b"unused", tokens=[tok3], seen=seen3, ttl=0.0, now=None)
    await store.write(key3, b"old", tokens=[tok3], seen=None, ttl=60.0, now=None)
    assert await store.write(key3, b"unused", tokens=[tok3], seen=seen3, ttl=0.0, now=None)
    cleared3, _ = await store.read(key3, [tok3], now=None)
    assert cleared3 is None

    await store.write(key3, b"old", tokens=[tok3], seen=None, ttl=60.0, now=None)
    _, seen3 = await store.read(key3, [tok3], now=None)

    async def write_fresh_3() -> None:
        await store.write(key3, b"fresh", tokens=[tok3], seen=None, ttl=60.0, now=None, renew=tok3)

    raced3 = MemcachedCache(_InterleaveBeforeStore(real, on_store=write_fresh_3), 30.0)
    assert not await raced3.write(
        key3, b"unused", tokens=[tok3], seen=seen3, ttl=0.0, now=None, renew=None
    )
    entry3, current3 = await store.read(key3, [tok3], now=None)
    assert entry3 is not None
    assert entry3.value == b"fresh"
    assert entry3.tokens == current3


async def test_seen_write_retries_benign_cas_conflicts_and_gives_up_when_stuck(
    memcached_client: emcache.Client, prefix: str
) -> None:
    store = MemcachedStore(memcached_client, token_ttl=30.0)
    real = cast("MemcachedBackend", vars(store)["_backend"])

    key4, tok4 = f"{prefix}:c:cas-retry", f"{prefix}:t:cas-retry"
    _, seen4 = await store.read(key4, [tok4], now=None)

    async def peer_same_token() -> None:
        await store.write(key4, b"peer", tokens=[tok4], seen=seen4, ttl=60.0, now=None)

    raced4 = MemcachedCache(_InterleaveBeforeStore(real, on_store=peer_same_token), 30.0)
    assert await raced4.write(
        key4, b"mine", tokens=[tok4], seen=seen4, ttl=60.0, now=None, renew=None
    )
    entry4, _ = await store.read(key4, [tok4], now=None)
    assert entry4 is not None
    assert entry4.value == b"mine"

    # Exhausting CAS retries returns False without hanging.
    key5, tok5 = f"{prefix}:c:cas-exhaust", f"{prefix}:t:cas-exhaust"
    _, seen5 = await store.read(key5, [tok5], now=None)
    stuck = MemcachedCache(_InterleaveBeforeStore(real, on_store=None, always_fail=True), 30.0)
    assert not await stuck.write(
        key5, b"never", tokens=[tok5], seen=seen5, ttl=60.0, now=None, renew=None
    )


class _InterleaveTokenCas(_InterleavingMemcached):
    """Intercepts the first `cas` call on a token key (`t:...`)."""

    def __init__(
        self,
        real: "MemcachedBackend",
        *,
        token_key: bytes,
        on_token_cas: Callable[[], Awaitable[None]] | None,
        always_fail: bool = False,
    ) -> None:
        super().__init__(real)
        self._token_key = token_key
        self._on_token_cas = on_token_cas
        self._always_fail = always_fail

    async def cas(self, key: bytes, value: bytes, cas_token: int, exptime: int) -> bool:
        if key == self._token_key:
            if not self._fired and self._on_token_cas is not None:
                self._fired = True
                await self._on_token_cas()
            if self._always_fail:
                return False
        return await self._real.cas(key, value, cas_token, exptime)


async def test_token_extension_retries_after_same_token_cas_conflict(
    memcached_client: emcache.Client, prefix: str
) -> None:
    store = MemcachedStore(memcached_client, token_ttl=30.0)
    real = cast("MemcachedBackend", vars(store)["_backend"])

    # 1. Concurrent short-write wins the first token CAS; long-write retries and keeps longer TTL.
    tok1 = f"{prefix}:t:ext-race-1"
    tok1_key = encode_key("t", tok1)
    _, (tok1_val,) = await store.read(f"{prefix}:c:seed1", [tok1], now=None)

    async def short_write_wins() -> None:
        await store.write(f"{prefix}:c:short1", b"s", tokens=[tok1], seen=None, ttl=120.0, now=None)

    long_cache = MemcachedCache(
        _InterleaveTokenCas(real, token_key=tok1_key, on_token_cas=short_write_wins), 30.0
    )
    assert await long_cache.write(
        f"{prefix}:c:long1", b"l", tokens=[tok1], seen=None, ttl=3600.0, now=None, renew=None
    )
    item1 = await memcached_client.get(tok1_key)
    assert item1 is not None
    stored_val1, stored_exp1 = item1.value.decode().split()
    assert stored_val1 == tok1_val
    assert float(stored_exp1) > time.time() + 3500.0

    # 2. Concurrent rotation wins the token CAS; retry preserves the rotated token.
    tok2 = f"{prefix}:t:ext-race-2"
    tok2_key = encode_key("t", tok2)
    await store.read(f"{prefix}:c:seed2", [tok2], now=None)

    async def rotate_wins() -> None:
        await real.set(tok2_key, f"rotated {time.time() + 60:.6f}".encode(), 60)

    rot_cache = MemcachedCache(
        _InterleaveTokenCas(real, token_key=tok2_key, on_token_cas=rotate_wins), 30.0
    )
    assert await rot_cache.write(
        f"{prefix}:c:long2", b"l", tokens=[tok2], seen=None, ttl=3600.0, now=None, renew=None
    )
    item2 = await memcached_client.get(tok2_key)
    assert item2 is not None
    assert item2.value.startswith(b"rotated ")

    # 3. Exhausting token-extension CAS retries returns cleanly without hanging.
    tok3 = f"{prefix}:t:ext-race-3"
    tok3_key = encode_key("t", tok3)
    await store.read(f"{prefix}:c:seed3", [tok3], now=None)
    stuck_ext = MemcachedCache(
        _InterleaveTokenCas(real, token_key=tok3_key, on_token_cas=None, always_fail=True), 30.0
    )
    assert await stuck_ext.write(
        f"{prefix}:c:long3", b"l", tokens=[tok3], seen=None, ttl=3600.0, now=None, renew=None
    )
