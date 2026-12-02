"""What a cache store that holds locks must do, whatever it is built on.

Subclass :class:`LockingStoreContract` in a test module and provide a ``locks``
fixture.
"""

import asyncio

import pytest

from paceapi.stores.caching import LockingStore


class LockingStoreContract:
    pytestmark = pytest.mark.anyio

    async def test_a_lock_that_is_free_is_taken_and_then_it_is_not_free(
        self, locks: LockingStore
    ) -> None:
        held = await locks.acquire("lock:a", ttl=30.0)
        assert isinstance(held, str)
        assert held
        assert await locks.acquire("lock:a", ttl=30.0) is None

    async def test_a_lock_is_free_again_once_its_holder_lets_go(self, locks: LockingStore) -> None:
        held = await locks.acquire("lock:a", ttl=30.0)
        assert held is not None
        await locks.release("lock:a", held)
        again = await locks.acquire("lock:a", ttl=30.0)
        assert again is not None
        assert again != held  # each holding has a proof of its own

    async def test_only_its_holder_can_let_a_lock_go(self, locks: LockingStore) -> None:
        # Someone whose lock ran out, and was taken by another, must not release the other's.
        held = await locks.acquire("lock:a", ttl=30.0)
        assert held is not None
        await locks.release("lock:a", "somebody else's proof")
        assert await locks.acquire("lock:a", ttl=30.0) is None
        await locks.release("lock:a", held)
        assert await locks.acquire("lock:a", ttl=30.0) is not None

    async def test_a_lock_lets_go_of_itself_when_its_time_is_up(self, locks: LockingStore) -> None:
        # Its holder may have died with it.
        # Half a second, so that a slow machine does not find it gone at the second line.
        assert await locks.acquire("lock:a", ttl=0.5) is not None
        assert await locks.acquire("lock:a", ttl=0.5) is None
        await asyncio.sleep(0.6)
        assert await locks.acquire("lock:a", ttl=0.5) is not None

    async def test_each_name_is_a_lock_of_its_own(self, locks: LockingStore) -> None:
        assert await locks.acquire("lock:a", ttl=30.0) is not None
        assert await locks.acquire("lock:b", ttl=30.0) is not None

    async def test_letting_go_of_what_nobody_holds_is_not_an_error(
        self, locks: LockingStore
    ) -> None:
        await locks.release("lock:never", "no proof at all")
