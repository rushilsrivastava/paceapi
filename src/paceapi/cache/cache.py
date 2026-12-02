"""A cache: where values are kept for a while."""

from collections.abc import Sequence
from typing import final

from paceapi.cache._backend import Backend
from paceapi.cache._checks import (
    a_cache_store,
    a_serializer,
    an_instance,
    named,
    plain_observers,
    whole,
)
from paceapi.cache._handle import Handle
from paceapi.cache._names import cache_token, keys_under
from paceapi.cache._values import Keeping, lifetime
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

    await users.scope(42).set("profile", profile, ttl=600)
    profile = await users.scope(42).get("profile")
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
        observers: Told about everything the cache does, and every failure
            of its store. Their methods are called synchronously. One that
            raises is logged, and the call carries on.

    A store that fails is logged on the `paceapi` logger, at most once a
    minute while it lasts, whether or not anything observes the cache.

    Raises:
        TypeError: If the store or the serializer is a class instead of
            an instance or is not one a cache can use, an observer's
            methods are async, or an argument is of the wrong kind.
        ValueError: If the time to live is not more than zero and finite, or
            the prefix is empty.
    """

    def __init__(  # noqa: PLR0913 - each option is independent and all but the store keyword-only
        self,
        store: CacheStore | None = None,
        *,
        ttl: float | None = None,
        clock: Clock | None = None,
        prefix: str = "pace",
        serializer: Serializer | None = None,
        observers: Sequence[CacheObserver] = (),
    ) -> None:
        an_instance("store", store)
        self._ttl = None if ttl is None else lifetime(ttl)
        self._serializer = JSONSerializer() if serializer is None else serializer
        a_serializer(self._serializer)
        chosen = MemoryStore() if store is None else store
        a_cache_store(chosen)
        watching = plain_observers(observers)
        self._backend = Backend(chosen, clock, part(named("prefix", prefix)), watching)

    def namespace(
        self,
        name: str,
        *,
        ttl: float | None = None,
        serializer: Serializer | None = None,
        schema: int = 1,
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

        Raises:
            TypeError: If the name is not text, the time to live is not a
                number, the serializer is not one, or the schema number is
                not a whole number.
            ValueError: If the name is empty, or the time to live is not
                more than zero and finite.
        """
        chosen = self._serializer if serializer is None else serializer
        a_serializer(chosen)
        how = Keeping(self._ttl if ttl is None else lifetime(ttl), chosen, whole("schema", schema))
        return Namespace(Handle(self._backend, named("namespace", name), None, how))

    async def invalidate(self) -> None:
        """Make everything in this cache stale, in one step.

        Nothing is removed from the store. What was cached can no longer be
        read, and is replaced as values are set again or runs out its time.

        Raises:
            Exception: Whatever the store raised, if it could not do it.
        """
        await self._backend.replace(cache_token(self._backend.prefix), _ALL, "invalidate")
        self._backend.tell(_ALL, "invalidate")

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
        await self._backend.replace(cache_token(self._backend.prefix), _ALL, "purge")
        removed = await self._backend.sweep(keys_under(self._backend.prefix), _ALL)
        self._backend.tell(_ALL, "purge")
        return removed
