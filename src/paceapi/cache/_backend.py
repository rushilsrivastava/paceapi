"""What every handle of one cache shares: its store, its clock, its prefix and who is watching."""

import asyncio
import logging
import time
from collections.abc import Callable, Coroutine, Sequence
from typing import TYPE_CHECKING, Final, cast, final

from paceapi._flight import Flight
from paceapi._logs import say
from paceapi.cache._locks import About, Locks
from paceapi.cache._names import Place, cache_token
from paceapi.cache._switch import Switch
from paceapi.cache._told import Told
from paceapi.clock import Clock
from paceapi.keys import Key
from paceapi.observe import CacheErrorSource, CacheObserver, CacheOperation, CacheOutcome
from paceapi.stores.caching import CacheStore, SelectiveSweepingStore, SweepingStore

if TYPE_CHECKING:
    from paceapi.cache._values import Unwritten

_RETRY_REFRESH: Final = 5.0
"""How many seconds a value is left alone after loading it again behind has failed,
or has been left to another process."""

_REMEMBERED_FAILURES: Final = 1024
"""How many values' failed loads are remembered at once."""

monotonic = time.monotonic

type Flying = tuple[str, bytes, tuple[str, ...] | None]
"""What a load in flight is known by: the value's key, its stamp, and the tokens its caller saw."""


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
        credentials: The request headers that say who a request is from,
            or `None` if the cache was told of none.
        caller: The key that says who a request is from, or `None` if
            the cache was given none.
        clock: Where the time handed to the store comes from, or `None`
            for the store's own.
        flight: What makes a missing value be loaded once for everyone who
            asks for it at the same moment.
        locks: The store's locks, for values made once across processes.
        switch: Whether the cache is on. Off, the store is never asked
            anything: every read finds nothing, and no change is made.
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
        enabled: bool = True,
        credentials: Sequence[str] | None = None,
        caller: Key | None = None,
    ) -> None:
        self._store = store
        self.caller: Key | None = caller
        self.credentials: tuple[str, ...] | None = (
            None if credentials is None else tuple(credentials)
        )
        self.switch: Switch = Switch(on=enabled)
        self._timeout = timeout
        self.clock: Clock | None = clock
        self.prefix = prefix
        # The clock is looked up each time it is read, so that it is this module's.
        self._told = Told(observers, lambda: monotonic())  # noqa: PLW0108 - looked up when called
        # Loads in flight, by the value's key, its stamp and the tokens its caller saw.
        self.flight: Flight[Flying, bytes | Unwritten] = Flight()
        self.refreshing: set[Flying] = set()
        # When loading a value again behind last failed, by the value's key, oldest first.
        self._not_refreshed: dict[str, float] = {}
        # Whether a purge has logged that this store removes nothing.
        self._said_nothing_is_removed = False
        # Whether a purge of other releases has logged that this store removes none of them.
        self._said_none_are_picked = False
        # What is running behind the calls that began it, held so that it is not dropped.
        self._behind: set[asyncio.Future[None] | asyncio.Future[Exception | None]] = set()
        self.locks: Locks = Locks(
            store,
            ttl=lock_ttl,
            longest_wait=lock_wait,
            timeout=timeout,
            failed=self.failed,
            spawn=self.spawn,
        )

    @property
    def store(self) -> CacheStore:
        """The store that is asked.

        Set, it is the store asked from then on. What a call already under
        way goes on to ask, it asks of that one too. What was remembered
        of the one before is forgotten: which values were not to be
        loaded again yet, and that a purge had said it removes nothing,
        of everything or of other releases.

        Raises:
            TypeError: If it is set to a store that cannot hold a lock,
                and a lock has been asked for in this cache.
        """
        return self._store

    @store.setter
    def store(self, store: CacheStore) -> None:
        self.locks.keep_in(store)
        self._store = store
        self._not_refreshed.clear()
        self._said_nothing_is_removed = False
        self._said_none_are_picked = False

    def tell(self, about: About, outcome: CacheOutcome) -> None:
        """Tell the observers what the cache did."""
        self._told.did(about, outcome)

    def failed(
        self,
        about: About,
        doing: CacheOperation,
        error: Exception,
        *,
        what: CacheErrorSource = "store",
        raised: bool = False,
    ) -> None:
        """Tell the observers that the store, or a serializer, failed, and log it now and then.

        As a warning, or as an error if it is `raised` to the caller.
        """
        self._told.failed(about, doing, error, what=what, raised=raised)

    @property
    def enabled(self) -> bool:
        """Whether the cache is on."""
        return self.switch.enabled

    async def _on(self) -> bool:
        """Whether the store may be asked, once what is owed for the time it was off is made good.

        What was kept before a change that was dropped is made out of date
        first. The cache may be turned off while that is done, so it is
        asked again afterwards.
        """
        await self.switch.settle(lambda: self._store.replace(cache_token(self.prefix)))
        return self.enabled

    async def read(self, where: Place) -> tuple[bytes | None, tuple[str, ...] | None, float]:
        """Read a value, if it is there and nothing it was written under has changed.

        Returns:
            The value or `None`; the tokens as they are now, for a writer
            to hand back, or `None` if the store failed; and how many
            seconds the store will keep the value for.
        """
        try:
            async with asyncio.timeout(self._timeout):
                if not await self._on():
                    # As from a store that cannot be read: the value is made, and not kept.
                    return None, None, 0.0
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
    ) -> bool:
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

        Returns:
            Whether it was kept.
        """
        kept: bool | None = None
        try:
            async with asyncio.timeout(self._timeout):
                if await self._on():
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
            self.failed(where.about, "set", error, raised=must)
            if must:
                raise
            return False
        if kept is None:
            if must:
                self.switch.dropped()  # asked for outright: a change, and not a value made
            self.tell(where.about, "skip")
            return False
        if kept:
            self.tell(where.about, "set")
        return kept

    async def remove(self, where: Place, renew: str) -> None:
        """Remove one value, and renew a token in the same step."""
        try:
            async with asyncio.timeout(self._timeout):
                on = await self._on()
                if on:
                    await self._store.remove(where.key, renew=renew)
        except Exception as error:
            self.failed(where.about, "delete", error, raised=True)
            raise
        if not on:
            self.switch.dropped()
        self.tell(where.about, "delete" if on else "skip")

    async def replace(self, token: str, about: About, doing: CacheOperation) -> bool:
        """Give a token a new value, which makes everything written under it stale.

        Returns:
            Whether it was done: not while the cache is off.
        """
        try:
            async with asyncio.timeout(self._timeout):
                on = await self._on()
                if on:
                    await self._store.replace(token)
        except Exception as error:
            self.failed(about, doing, error, raised=True)
            raise
        if not on:
            self.switch.dropped()
        return on

    async def sweep(self, prefix: str, about: About) -> int:
        """Remove every value whose key starts with a prefix, if the store can.

        A store without `sweep`, as `MemcachedStore` is, removes nothing: what
        the purge invalidated can no longer be read, and expires on its own.
        That is logged the first time, and not again for this cache.

        Returns:
            How many were removed.
        """
        if not callable(getattr(self._store, "sweep", None)):
            if not self._said_nothing_is_removed:
                self._said_nothing_is_removed = True
                say(
                    logging.WARNING,
                    "This cache's store, %s, cannot remove values by prefix. purge() invalidated "
                    "everything it covers and removed nothing: call invalidate() instead.",
                    type(self._store).__name__,
                )
            return 0
        try:
            return await cast("SweepingStore", self._store).sweep(prefix)
        except Exception as error:
            self.failed(about, "purge", error, raised=True)
            raise

    async def sweep_if(self, prefix: str, gone: Callable[[str], bool], about: About) -> int:
        """Remove the values under a prefix that are picked, if the store can.

        A store without `sweep_if`, as `MemcachedStore` is, removes nothing:
        the values expire on their own. That is logged the first time, and
        not again for this cache.

        Returns:
            How many were removed.
        """
        if not callable(getattr(self._store, "sweep_if", None)):
            if not self._said_none_are_picked:
                self._said_none_are_picked = True
                say(
                    logging.WARNING,
                    "This cache's store, %s, cannot remove some of the values under a prefix. "
                    "purge_other_releases() removed nothing: what other releases kept expires "
                    "by its TTL.",
                    type(self._store).__name__,
                )
            return 0
        try:
            return await cast("SelectiveSweepingStore", self._store).sweep_if(prefix, gone)
        except Exception as error:
            self.failed(about, "purge", error, raised=True)
            raise

    def spawn(self, work: Coroutine[object, object, None]) -> None:
        """Run something behind the call that asked for it, and keep hold of it until it is done."""
        task = asyncio.ensure_future(work)
        self._behind.add(task)
        task.add_done_callback(self._behind.discard)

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
        """Whether a value may be loaded again behind: not if it has just been put off.

        A function that fails keeps failing for a while, and every request
        for a value that is running out would otherwise call it again.
        """
        put_off_at = self._not_refreshed.get(key)
        return put_off_at is None or monotonic() - put_off_at >= _RETRY_REFRESH

    def put_off(self, key: str) -> None:
        """Leave a value alone for a while: it is not loaded again behind until then.

        For one that another process holds the lock for, as well as one
        that could not be loaded. Every request for it in the meantime
        would otherwise ask the store for the lock again.
        """
        self._not_refreshed.pop(key, None)
        self._not_refreshed[key] = monotonic()
        if len(self._not_refreshed) > _REMEMBERED_FAILURES:
            del self._not_refreshed[next(iter(self._not_refreshed))]

    def not_refreshed(self, where: Place, error: Exception, what: CacheErrorSource) -> None:
        """Note that a value could not be loaded again, tell observers, and log it now and then."""
        self.put_off(where.key)
        self._told.not_loaded(where.about, error, _RETRY_REFRESH, what)

    def _now(self) -> float | None:
        return None if self.clock is None else self.clock.now()
