"""What every handle of one cache shares: its store, its clock, its prefix and who is watching."""

import asyncio
import logging
import math
import time
from collections.abc import Callable, Coroutine, Sequence
from typing import Final, cast, final

from paceapi.cache._names import Place
from paceapi.clock import Clock
from paceapi.flight import Flight
from paceapi.observe import (
    CacheErrorEvent,
    CacheEvent,
    CacheObserver,
    CacheOperation,
    CacheOutcome,
)
from paceapi.stores.caching import CacheStore, LockingStore

_LOG_EVERY: Final = 60.0
"""A store that keeps failing is logged once in this many seconds, and so is an observer."""

_RETRY_REFRESH: Final = 5.0
"""How many seconds a value is left alone after loading it again behind has failed."""

_REMEMBERED_FAILURES: Final = 1024
"""How many values' failed loads are remembered at once."""

_logger = logging.getLogger("paceapi")
monotonic = time.monotonic

type Flying = tuple[str, bytes, tuple[str, ...] | None]
"""What a load in flight is known by: the value's key, its stamp, and the tokens its caller saw."""

type About = tuple[str | None, str | None, str | None]
"""A namespace, an entity and a resource, any of which may be left out."""


@final
class Backend:
    """A cache's store, asked on behalf of its namespaces.

    Every call to the store goes through here, which is where a failure is
    told to the observers and logged, and where a call that takes longer
    than the cache allows is given up as one. A read that fails is a miss. A change that fails
    is raised again, because a change that did not happen leaves an old
    value to be served.

    Attributes:
        prefix: What every name this cache uses in the store starts with,
            already escaped.
        flight: What makes a missing value be loaded once for everyone who
            asks for it at the same moment.
        lock_wait: How many seconds a caller waits for a value that another
            process holds the lock for, before making it as well.
        refreshing: The values that are being loaded again behind a call.
    """

    def __init__(  # noqa: PLR0913 - a cache's settings, handed over once
        self,
        store: CacheStore,
        clock: Clock | None,
        prefix: str,
        observers: Sequence[CacheObserver],
        timeout: float | None = None,
        *,
        lock_ttl: float = 30.0,
        lock_wait: float = 5.0,
    ) -> None:
        self._store = store
        self._timeout = timeout
        self._lock_ttl = lock_ttl
        self.lock_wait = lock_wait
        self._clock = clock
        self.prefix = prefix
        self._observers = tuple(observers)
        self._logged = -math.inf
        # Loads in flight, by the value's key, its stamp and the tokens its caller saw.
        self.flight: Flight[Flying, bytes] = Flight()
        self.refreshing: set[Flying] = set()
        self._failure_logged = -math.inf
        self._refresh_logged = -math.inf
        # When loading a value again behind last failed, by the value's key, oldest first.
        self._not_refreshed: dict[str, float] = {}
        # What is running behind the calls that began it, held so that it is not dropped.
        self._behind: set[asyncio.Future[None] | asyncio.Future[Exception | None]] = set()

    def tell(self, about: About, outcome: CacheOutcome) -> None:
        """Tell the observers what the cache did."""
        event = CacheEvent(*about, outcome)
        self._each(lambda observer: observer.on_cache(event))

    async def read(self, where: Place) -> tuple[bytes | None, tuple[str, ...] | None, float]:
        """Read a value, if it is there and nothing it was written under has changed.

        Returns:
            The value or `None`; the tokens as they are now, for a writer
            to hand back, or `None` if the store failed; and how many
            seconds the store will keep the value for.
        """
        try:
            async with asyncio.timeout(self._timeout):
                entry, current = await self._store.read(where.key, where.tokens, now=self._now())
        except Exception as error:  # noqa: BLE001 - a store that fails, or is too slow, is a miss
            self.failed(where.about, "get", error)
            return None, None, 0.0
        if entry is None or entry.tokens != current:
            return None, current, 0.0
        return entry.value, current, entry.expires_in

    async def write(  # noqa: PLR0913 - a value, what it goes under, and what a failure means
        self,
        where: Place,
        value: bytes,
        *,
        seen: tuple[str, ...] | None,
        ttl: float,
        must: bool,
        renew: str | None = None,
    ) -> None:
        """Store a value, under the tokens its writer saw or under those of this moment.

        Args:
            where: The value's place.
            value: The value, as it is kept.
            seen: The tokens its writer read earlier, or `None` for those of
                now. A value whose tokens have changed since is not kept,
                and nobody is told that it was.
            ttl: How many seconds to keep it.
            must: Whether a store that fails is an error for the caller. It
                is when the caller asked for the value to be replaced.
            renew: A token to renew in the same step.
        """
        try:
            async with asyncio.timeout(self._timeout):
                kept = await self._store.write(
                    where.key,
                    value,
                    tokens=where.tokens,
                    seen=seen,
                    ttl=ttl,
                    now=self._now(),
                    renew=renew,
                )
        except Exception as error:
            self.failed(where.about, "set", error)
            if must:
                raise
            return
        if kept:
            self.tell(where.about, "set")

    async def remove(self, where: Place, renew: str) -> None:
        """Remove one value, and renew a token in the same step."""
        try:
            async with asyncio.timeout(self._timeout):
                await self._store.remove(where.key, renew=renew)
        except Exception as error:
            self.failed(where.about, "delete", error)
            raise
        self.tell(where.about, "delete")

    async def replace(self, token: str, about: About, doing: CacheOperation) -> None:
        """Give a token a new value, which makes everything written under it stale."""
        try:
            async with asyncio.timeout(self._timeout):
                await self._store.replace(token)
        except Exception as error:
            self.failed(about, doing, error)
            raise

    async def sweep(self, prefix: str, about: About) -> int:
        """Remove every value whose key starts with a prefix.

        Returns:
            How many were removed.
        """
        try:
            return await self._store.sweep(prefix)
        except Exception as error:
            self.failed(about, "purge", error)
            raise

    def spawn(self, work: Coroutine[object, object, None]) -> None:
        """Run something behind the call that asked for it, and keep hold of it until it is done."""
        task = asyncio.ensure_future(work)
        self._behind.add(task)
        task.add_done_callback(self._behind.discard)

    def must_lock(self) -> None:
        """Refuse to go on if the store has no locks to give.

        Raises:
            TypeError: If the store cannot hold a lock.
        """
        if not (hasattr(self._store, "acquire") and hasattr(self._store, "release")):
            msg = (
                f"{type(self._store).__name__} cannot hold a lock, so a value cannot be made "
                "once across processes in it: leave lock= out, or use a store that has "
                "acquire and release, as MemoryStore and RedisStore have."
            )
            raise TypeError(msg)

    async def acquire(self, where: Place) -> str | None:
        """Take the lock a value is made under.

        Returns:
            What proves it is held; `None` if another process holds it;
            or `""` if the store could not say, in which case the value is
            made without one.
        """
        try:
            async with asyncio.timeout(self._timeout):
                return await self._locks.acquire(f"{where.key}:lock", ttl=self._lock_ttl)
        except Exception as error:  # noqa: BLE001 - without a lock, the value is made anyway
            self.failed(where.about, "lock", error)
            return ""

    async def release(self, where: Place, held: str) -> None:
        """Let go of the lock a value was made under. It lets go of itself if this fails."""
        try:
            async with asyncio.timeout(self._timeout):
                await self._locks.release(f"{where.key}:lock", held)
        except Exception as error:  # noqa: BLE001 - told, and the lock runs out by itself
            self.failed(where.about, "lock", error)

    @property
    def _locks(self) -> LockingStore:
        return cast("LockingStore", self._store)

    async def finish(self, work: Coroutine[object, object, None]) -> None:
        """Do something to the end, even if whoever asked for it is cancelled meanwhile.

        For what must not be left half done: an invalidation that follows
        a change which has already been made. A caller that is cancelled
        stops waiting, and the work goes on.

        Raises:
            Exception: Whatever the work raised, if the caller is still
                there to be told.
        """

        async def to_the_end() -> Exception | None:
            # The error is handed back, not raised: with its caller gone there would
            # be nobody to raise it to, and asyncio reports a task that fails unheard.
            try:
                await work
            except Exception as error:  # noqa: BLE001 - raised again below, by whoever waited
                return error
            return None

        task = asyncio.ensure_future(to_the_end())
        self._behind.add(task)
        task.add_done_callback(self._behind.discard)
        error = await asyncio.shield(task)
        if error is not None:
            raise error

    async def drain(self) -> None:
        """Wait for everything that is running behind."""
        while self._behind:
            # `wait`, and not `gather`: over tasks that are all finished, `gather` is done
            # at once and never lets the loop let go of them, so this would spin for
            # ever. And cancelling `gather` cancels what it waits for.
            await asyncio.wait(self._behind)

    def may_refresh(self, key: str) -> bool:
        """Whether a value may be loaded again behind: not if that has just failed.

        A function that fails keeps failing for a while, and every request
        for a value that is running out would otherwise call it again.
        """
        failed_at = self._not_refreshed.get(key)
        return failed_at is None or monotonic() - failed_at >= _RETRY_REFRESH

    def not_refreshed(self, where: Place, error: Exception) -> None:
        """Note that a value could not be loaded again, tell observers, and log it now and then."""
        now = monotonic()
        self._not_refreshed.pop(where.key, None)
        self._not_refreshed[where.key] = now
        if len(self._not_refreshed) > _REMEMBERED_FAILURES:
            del self._not_refreshed[next(iter(self._not_refreshed))]
        event = CacheErrorEvent(*where.about, "refresh", error)
        self._each(lambda observer: observer.on_cache_error(event))
        if now - self._refresh_logged >= _LOG_EVERY:
            self._refresh_logged = now
            _logger.error(
                "A cached value (namespace %r, entity %r, resource %r) could not be loaded again "
                "behind the one that is running out, which goes on being served until its time "
                "is up. It is not tried again for %d seconds. "
                "This is logged at most once every %d seconds while it lasts.",
                *where.about,
                _RETRY_REFRESH,
                _LOG_EVERY,
                exc_info=error,
            )

    def failed(
        self, about: About, doing: CacheOperation, error: Exception, *, what: str = "store"
    ) -> None:
        """Tell the observers that the store, or a serializer, failed, and log it now and then."""
        event = CacheErrorEvent(*about, doing, error)
        self._each(lambda observer: observer.on_cache_error(event))
        now = monotonic()
        if now - self._failure_logged >= _LOG_EVERY:
            self._failure_logged = now
            _logger.error(
                "The cache's %s failed on %s. A read that fails is a miss, and a change "
                "that fails is raised to its caller. "
                "This is logged at most once every %d seconds while it lasts.",
                what,
                doing,
                _LOG_EVERY,
                exc_info=error,
            )

    def _each(self, send: Callable[[CacheObserver], None]) -> None:
        for observer in self._observers:
            try:
                send(observer)
            except Exception:
                # An observer must never break a call.
                now = monotonic()
                if now - self._logged >= _LOG_EVERY:
                    self._logged = now
                    _logger.exception(
                        "A cache observer raised; the call carries on without it. "
                        "This is logged at most once every %d seconds.",
                        _LOG_EVERY,
                    )

    def _now(self) -> float | None:
        return None if self._clock is None else self._clock.now()
