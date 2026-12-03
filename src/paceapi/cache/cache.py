"""A cache: where values are kept for a while."""

from collections.abc import Generator, Sequence
from contextlib import contextmanager
from typing import final

from paceapi._headers import names_of_headers
from paceapi.cache._backend import Backend
from paceapi.cache._checks import (
    a_cache_store,
    a_serializer,
    an_instance,
    named,
    plain_observers,
    whole,
    yes_or_no,
)
from paceapi.cache._handle import Handle
from paceapi.cache._names import cache_token, keys_under
from paceapi.cache._values import Keeping, fraction, lifetime, seconds
from paceapi.cache.namespace import Namespace
from paceapi.cache.serializers import JSONSerializer, Serializer
from paceapi.clock import Clock
from paceapi.observe import CacheObserver
from paceapi.stores._names import part
from paceapi.stores.caching import CacheStore
from paceapi.stores.memory import MemoryStore

_ALL = (None, None, None)
"""How an event names the whole cache: no namespace, no entity, no resource."""


@final
class Cache:
    """Keep values for a while, so that they need not be worked out every time.

    ```python
    cache = Cache()
    users = cache.namespace("user")

    await users.entity(42).set("profile", profile, ttl=600)
    profile = await users.entity(42).get("profile")
    ```

    A value lives under a namespace, an entity within it if there is one,
    and a resource: `user` / `42` / `profile`. Every value has a time to
    live, and is gone when it is up.

    A value is kept as JSON unless the cache or the namespace is given
    another serializer: text, numbers, true and false, `None`, and lists
    and dictionaries of those.

    Args:
        store: Where the values are kept. Defaults to a
            [`MemoryStore`][paceapi.stores.memory.MemoryStore] of its own,
            which is not shared between processes.
        ttl: How many seconds to keep a value when neither the call nor the
            namespace says. With none of the three, setting a value is an
            error.
        clock: Where the time comes from. Give one to control time in
            tests. Without one the store uses its own clock.
        prefix: What every name this cache uses in the store starts with.
            Two caches that share a store need different prefixes.
        serializer: What turns values into bytes and back. Defaults to a
            [`JSONSerializer`][paceapi.cache.serializers.JSONSerializer].
            A namespace can have one of its own.
        jitter: A fraction of its time to live, from 0 up to 1, that a
            value which had to be made may be kept the less for, at
            random: with 0.1, a value made for 600 seconds is kept for
            between 540 and 600. Values made at the same moment then do
            not all run out, and get made again, at the same moment. A
            value that is `set` is kept for exactly what was said.
        release: A name for this release of your app, such as the commit it
            was built from. With one, a value is kept for the release that
            made it: while two releases run side by side, as they do when
            one is being replaced, neither reads what the other cached,
            and nothing has to be cleared when a release goes out. An
            invalidation by either still reaches both, and so does a
            `set` or a `delete`, which says the data has changed: the
            other release's value for that name is then a miss. The price
            is a cache that starts empty with every release. A namespace made
            with `persistent=True` is kept from one release to the next.
        store_timeout: The longest one call to the store may take, in
            seconds. A read that takes longer is a miss, and a change that
            takes longer raises `TimeoutError`, though the store may have
            made it all the same. `None` waits for as long as the store
            takes. A purge is not timed.
        lock_ttl: For values made with `lock=True`: how many seconds the
            store's lock is held before it lets go of itself, in case the
            process that took it is gone. Longer than such a value takes
            to make.
        lock_wait: For values made with `lock=True`: how many seconds a
            caller waits for a value another process is making before it
            makes it as well. Shorter than your callers are themselves
            willing to wait: one that gives up first gets nothing.
        enabled: Whether to cache at all. When false the store is never
            touched: every value is made each time it is asked for, and
            comes back as it would from the cache; nothing is kept, and
            nothing is invalidated or removed. For running without the
            store, and for tests. A change that is asked for meanwhile
            (a `set`, a `delete`, an invalidation) is not forgotten: when
            the cache is on again, everything it kept before is made out
            of date before anything is read, so nothing the change would
            have touched is served. Other processes that share the store
            are told nothing until then.
        observers: Told about everything the cache does, and every failure
            of its store. Their methods are called synchronously. One that
            raises is logged, and the call carries on.
        credentials: The request headers that say who a request is from.
            A route whose responses are kept with
            [`response`][paceapi.cache.namespace.Namespace.response] keeps a
            copy for each caller whose request carries one of them. What is
            given takes the place of the two that are looked at otherwise.

    A store that fails is logged on the `paceapi` logger, at most once a
    minute while it lasts, whether or not anything observes the cache.

    Raises:
        TypeError: If the store or the serializer is a class instead of
            an instance or is not one a cache can use, an observer's
            methods are async, `credentials` is not a list of header names,
            or an argument is of the wrong kind.
        ValueError: If a time is not more than zero and finite, the prefix
            or the release is empty, or the jitter is not from 0 up to 1.
    """

    def __init__(  # noqa: PLR0913 - each option is independent and all but the store keyword-only
        self,
        store: CacheStore | None = None,
        *,
        ttl: float | None = None,
        clock: Clock | None = None,
        prefix: str = "pace",
        serializer: Serializer | None = None,
        jitter: float = 0.0,
        release: str | None = None,
        store_timeout: float | None = 1.0,
        lock_ttl: float = 30.0,
        lock_wait: float = 5.0,
        enabled: bool = True,
        observers: Sequence[CacheObserver] = (),
        credentials: Sequence[str] = ("Authorization", "Cookie"),
    ) -> None:
        an_instance("store", store)
        self._ttl = None if ttl is None else lifetime(ttl)
        self._jitter = fraction("jitter", jitter)
        self._release = None if release is None else named("release", release)
        timeout = None if store_timeout is None else seconds("store_timeout", store_timeout)
        self._serializer = JSONSerializer() if serializer is None else serializer
        a_serializer(self._serializer)
        chosen = MemoryStore() if store is None else store
        a_cache_store(chosen)
        watching = plain_observers(observers)
        self._backend = Backend(
            chosen,
            clock,
            part(named("prefix", prefix)),
            watching,
            timeout,
            lock_ttl=seconds("lock_ttl", lock_ttl),
            lock_wait=seconds("lock_wait", lock_wait),
            enabled=yes_or_no("enabled", enabled),
            credentials=names_of_headers("credentials", credentials),
        )

    @property
    def enabled(self) -> bool:
        """Whether the cache is on. It can be changed at any time.

        Setting it inside a [`disabled`][paceapi.cache.cache.Cache.disabled]
        block takes effect when the block is over.
        """
        return self._backend.enabled

    @enabled.setter
    def enabled(self, enabled: bool) -> None:
        self._backend.switch.on = yes_or_no("enabled", enabled)

    @contextmanager
    def disabled(self) -> Generator[None, None, None]:
        """Switch the cache off for the length of a `with` block.

        Meant for tests that are not about caching. The cache is off for
        the whole process, and not only for the task that opened the
        block: every other task finds it off as well. Blocks can be
        nested and can overlap, and the cache is on again when the last
        of them is over, if it was on before. Not for use as a decorator
        on an `async` function, where the block would be over before the
        function had run.
        """
        self._backend.switch.blocks += 1
        try:
            yield
        finally:
            self._backend.switch.blocks -= 1

    def namespace(  # noqa: PLR0913 - each option is independent and keyword-only
        self,
        name: str,
        *,
        ttl: float | None = None,
        serializer: Serializer | None = None,
        schema: int = 1,
        jitter: float | None = None,
        persistent: bool = False,
    ) -> Namespace:
        """Get the handle for a namespace. Getting it twice gives the same place.

        Args:
            name: The namespace's name, such as `"user"`.
            ttl: How many seconds to keep this namespace's values when the
                call does not say. Defaults to the cache's.
            serializer: What turns this namespace's values into bytes and
                back. Defaults to the cache's.
            schema: A number to raise when what this namespace's values
                mean has changed and nothing else would show it. Values
                kept under another number are misses, and are replaced as
                they are set again. Every handle for the namespace has to
                be given the same one.
            jitter: The fraction of its time to live that a value made in
                this namespace may be kept the less for. Defaults to the
                cache's.
            persistent: Whether this namespace's values are kept from one
                release to the next, when the cache has a `release`. For
                values that every release reads the same way, and that are
                worth more than a cold start.

        Raises:
            TypeError: If the name is not text, the time to live is not a
                number, the serializer is not one, or the schema number is
                not a whole number.
            ValueError: If the name is empty, the time to live is not more
                than zero and finite, or the jitter is not from 0 up to 1.
        """
        chosen = self._serializer if serializer is None else serializer
        a_serializer(chosen)
        how = Keeping(
            self._ttl if ttl is None else lifetime(ttl),
            chosen,
            whole("schema", schema),
            self._jitter if jitter is None else fraction("jitter", jitter),
            None if yes_or_no("persistent", persistent) else self._release,
        )
        return Namespace(Handle(self._backend, named("namespace", name), None, how))

    async def invalidate(self) -> None:
        """Make everything in this cache stale, in one step.

        Nothing is removed from the store. What was cached can no longer be
        read, and is replaced as values are set again or runs out its time.

        Raises:
            Exception: Whatever the store raised, if it could not do it.
        """
        done = await self._backend.replace(cache_token(self._backend.prefix), _ALL, "invalidate")
        self._backend.tell(_ALL, "invalidate" if done else "skip")

    async def drain(self) -> None:
        """Wait for every value that is being loaded behind a call that has returned.

        A cached function with `stale=` or `refresh_after=` serves a value
        that is running out and loads the next one behind it. Call this
        when the app shuts down, to let those finish, and in tests, before
        looking at what they did.
        """
        await self._backend.drain()

    async def purge(self) -> int:
        """Invalidate everything in this cache, and remove it from the store.

        The removing is housekeeping, for when the room is wanted back:
        after `invalidate()` alone nothing stale can be read. A store with
        a great many values works through them in steps.

        Returns:
            How many values were removed.

        Raises:
            Exception: Whatever the store raised, if it could not do it.
        """
        if not await self._backend.replace(cache_token(self._backend.prefix), _ALL, "purge"):
            self._backend.tell(_ALL, "skip")
            return 0
        removed = await self._backend.sweep(keys_under(self._backend.prefix), _ALL)
        self._backend.tell(_ALL, "purge")
        return removed
