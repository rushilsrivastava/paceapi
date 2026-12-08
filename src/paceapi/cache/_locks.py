"""A cache's use of the locks its store can hold."""

import asyncio
from collections.abc import Callable, Coroutine
from typing import cast, final

from paceapi.observe import CacheOperation
from paceapi.stores.caching import CacheStore, LockingStore

type About = tuple[str | None, str | None, str | None]
"""A namespace, an entity and a resource, any of which may be left out."""


@final
class Locks:
    """A store's locks, asked for on behalf of a cache.

    A lock is a courtesy between processes and never a promise, so nothing
    here raises what the store raised: a call that fails, or that takes
    longer than the cache allows, is told to the observers, and the value
    is made without the lock.

    Attributes:
        longest_wait: How many seconds a caller waits for a value that
            another process holds the lock for, before making it as well.
    """

    def __init__(  # noqa: PLR0913 - a cache's settings, handed over once
        self,
        store: CacheStore,
        *,
        ttl: float,
        longest_wait: float,
        timeout: float | None,
        failed: Callable[[About, CacheOperation, Exception], None],
        spawn: Callable[[Coroutine[object, object, None]], None],
    ) -> None:
        self._store = store
        # Whether a lock has been asked for here, which another store must then have.
        self._asked = False
        self._ttl = ttl
        self.longest_wait = longest_wait
        self._timeout = timeout
        self._failed = failed
        self._spawn = spawn

    def must_exist(self) -> None:
        """Refuse a lock that the store cannot hold.

        Raises:
            TypeError: If the store cannot hold a lock.
        """
        _must_lock(self._store)
        self._asked = True

    def keep_in(self, store: CacheStore) -> None:
        """Ask another store for locks from now on.

        Raises:
            TypeError: If a lock has been asked for here, and that store
                cannot hold one.
        """
        if self._asked:
            _must_lock(store)
        self._store = store

    async def acquire(self, about: About, name: str) -> str | None:
        """Take the lock a value is made under.

        The store is asked behind the caller. A caller that is cancelled
        while the answer is on its way would otherwise leave a lock that
        nobody makes anything under, in the way of everyone else until its
        time ran out. What such a caller got is let go again.

        Returns:
            What proves it is held; `None` if another process holds it;
            or `""` if the store could not say, in which case the value is
            made without one.
        """
        answer: asyncio.Future[str | None] = asyncio.get_running_loop().create_future()

        async def ask() -> None:
            held: str | None = ""
            try:
                held = await self._ask(about, name)
                if held and answer.cancelled():
                    await self.release(about, name, held)
            finally:
                # Whatever becomes of this, the caller is answered: nobody waits
                # without end for a lock.
                if not answer.done():
                    answer.set_result(held)

        self._spawn(ask())
        try:
            return await answer
        except asyncio.CancelledError:
            if answer.done() and not answer.cancelled() and (held := answer.result()):
                # The answer and the cancellation arrived together.
                self._spawn(self.release(about, name, held))
            raise

    async def release(self, about: About, name: str, held: str) -> None:
        """Let go of the lock a value was made under. It lets go of itself if this fails."""
        try:
            async with asyncio.timeout(self._timeout):
                await self._locking.release(name, held)
        except Exception as error:  # noqa: BLE001 - told, and the lock runs out by itself
            self._failed(about, "lock", error)

    async def _ask(self, about: About, name: str) -> str | None:
        try:
            async with asyncio.timeout(self._timeout):
                return await self._locking.acquire(name, ttl=self._ttl)
        except Exception as error:  # noqa: BLE001 - without a lock, the value is made anyway
            self._failed(about, "lock", error)
            return ""

    @property
    def _locking(self) -> LockingStore:
        return cast("LockingStore", self._store)


def _must_lock(store: CacheStore) -> None:
    if not (hasattr(store, "acquire") and hasattr(store, "release")):
        msg = (
            f"{type(store).__name__} cannot hold a lock, so a value cannot be made "
            "once across processes in it: leave lock= out, or use a store that has "
            "acquire and release, as MemoryStore and RedisStore have."
        )
        raise TypeError(msg)
