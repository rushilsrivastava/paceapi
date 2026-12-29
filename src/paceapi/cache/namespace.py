"""A handle to one namespace of a cache, or to one entity within it: `Namespace`."""

import uuid
from collections.abc import Awaitable, Callable
from typing import final, overload

from paceapi.cache import _decorators as decorators
from paceapi.cache._checks import entity_text
from paceapi.cache._decorating import Decorating
from paceapi.cache._handle import Handle


@final
class Namespace(Decorating):
    """A handle to the values of one namespace, or of one entity within it.

    Returned by [`Cache.namespace`][paceapi.cache.cache.Cache.namespace],
    and narrowed to one entity by
    [`entity`][paceapi.cache.namespace.Namespace.entity]. A handle holds
    no state of its own, so it can be created once and shared, or created
    each time it is needed.
    """

    def __init__(self, handle: Handle) -> None:
        self._handle = handle

    def __repr__(self) -> str:
        entity = "" if self._handle.entity is None else f", entity={self._handle.entity!r}"
        return f"Namespace({self._handle.name!r}{entity})"

    def entity(self, entity: str | int | uuid.UUID) -> "Namespace":
        """Return a handle narrowed to one entity, such as one user.

        Args:
            entity: The entity's ID, as a string, an integer or a UUID: a
                user's ID, for example. A UUID is stored as its string
                form, so a UUID and that string are the same entity.

        Raises:
            TypeError: If the entity is none of these types, or this
                handle already has an entity.
            ValueError: If the entity is an empty or whitespace-only string.
        """
        if self._handle.entity is not None:
            msg = f"{self!r} already has an entity; call entity() on the namespace itself."
            raise TypeError(msg)
        return Namespace(self._handle.narrowed(entity_text(entity)))

    @overload
    async def get(self, resource: str, default: object = None) -> object: ...
    @overload
    async def get[T](self, resource: str, *, type: type[T]) -> T | None: ...
    @overload
    async def get[T, D](self, resource: str, default: D, *, type: type[T]) -> T | D: ...
    async def get(
        self, resource: str, default: object = None, *, type: type[object] | None = None
    ) -> object:
        """Return a cached value, or `default` on a miss.

        Args:
            resource: The value's name within this namespace or entity.
            default: The value to return when nothing is cached under
                that name.
            type: The type the value was stored with, which it is returned
                as. A value stored with another type, or with none, is a
                miss.

        Returns:
            The value, as a copy: mutating it changes nothing in the
            cache.

        Raises:
            TypeError: If the serializer cannot store values of that type.
        """
        here = self._handle
        found = await here.look(here.place(resource), here.how.codec(type))
        return found.value if found.there else default

    async def set(
        self,
        resource: str,
        value: object,
        *,
        ttl: float | None = None,
        type: type[object] | None = None,
    ) -> None:
        """Store a value, replacing any value under that name.

        A value that `get_or_set` is computing for the same name at that
        moment is not stored: it was computed before this one was known.

        Args:
            resource: The value's name within this namespace or entity.
            value: The value, which the namespace's serializer must be
                able to serialize. For JSON with no type, that is strings,
                numbers, booleans, `None`, and lists and dictionaries of
                those.
            ttl: The TTL in seconds. Defaults to the namespace's, and then
                to the cache's.
            type: The type to store the value as, such as `Profile` or
                `list[Profile]`. Read it with the same type, and it is
                returned as that type. With no type, a dictionary's
                integer keys are returned as strings and a tuple as a
                list.

        Raises:
            TypeError: If no TTL is set anywhere, the TTL is not a number,
                the serializer cannot serialize the value, or the value
                is not of the given type.
            ValueError: If the TTL is not greater than zero and finite.
            Exception: The store's error, if the value could not be
                stored. The previous value may then still be served.
        """
        here = self._handle
        where, keep = here.place(resource), here.keep("set", ttl)
        await here.put(where, here.how.codec(type).pack(value), keep)

    async def delete(self, resource: str) -> None:
        """Remove one value, if present.

        A value that `get_or_set` is computing for the same name at that
        moment is not stored either.

        Raises:
            Exception: The store's error, if the value could not be
                removed.
        """
        await self._handle.remove(self._handle.place(resource))

    @overload
    async def get_or_set(
        self,
        resource: str,
        make: Callable[[], Awaitable[object]],
        *,
        ttl: float | None = None,
        lock: bool = False,
    ) -> object: ...
    @overload
    async def get_or_set[T](
        self,
        resource: str,
        make: Callable[[], Awaitable[T]],
        *,
        ttl: float | None = None,
        type: type[T],
        lock: bool = False,
    ) -> T: ...
    async def get_or_set(
        self,
        resource: str,
        make: Callable[[], Awaitable[object]],
        *,
        ttl: float | None = None,
        type: type[object] | None = None,
        lock: bool = False,
    ) -> object:
        """Return a cached value, computing and storing it first on a miss.

        Args:
            resource: The value's name within this namespace or entity.
            make: An async function with no arguments that computes the
                value. It is called only on a miss, and once for all the
                callers that request the same missing value at that
                moment: the others wait and receive its result. Callers
                whose reads an invalidation lands between may each call
                it. If the store cannot be read, or the cache is
                disabled, each caller calls it itself. It runs in its
                own task for the first of those callers. If that caller
                is cancelled, the task is cancelled with it, and one of
                the callers still waiting calls `make` again. If it
                raises, nothing is stored and the error propagates to
                every caller that waited.
            ttl: The TTL in seconds for a value that was computed.
            type: The type `make` returns, which the value is stored and
                returned as.
            lock: Whether to compute the value once across every process
                that shares the store, instead of once in each. The
                store's lock is acquired before `make` is called, and a
                process that does not acquire it waits up to the cache's
                `lock_wait` seconds for the value to appear before
                computing it as well. Use it for a value that is expensive
                to compute: every miss costs three more store calls, to
                acquire the lock, read the value again, and release the
                lock.

        Returns:
            The value as the cache stores it, whether it was cached or
            computed: a copy of the declared type or, with JSON and no
            type, a list where `make` returned a tuple. A store failure
            changes nothing here: the value is computed and returned.

        Raises:
            TypeError: If no TTL is set anywhere, the TTL is not a number,
                the serializer cannot serialize what `make` returned, or
                that value is not of the given type.
            ValueError: If the TTL is not greater than zero and finite.
        """
        here = self._handle
        times = decorators.times(here, here.keep("get_or_set", ttl), lock=lock)
        return await here.get_or_make(here.place(resource), here.how.codec(type), times, make)

    async def invalidate(self, resource: str | None = None) -> None:
        """Invalidate what this handle covers, in a single step.

        - **Namespace handle:** Everything in the namespace, with or
          without an entity.
        - **Entity handle:** Everything of that entity.
        - **With `resource`:** That one resource. On a handle without an
          entity, that is the resource that belongs to no entity, not
          every entity's resource of that name.

        Nothing is removed from the store: existing entries can no longer
        be read.

        Args:
            resource: One resource to invalidate, or `None` for everything
                this handle covers.

        Raises:
            TypeError: If the resource is not a string.
            ValueError: If the resource is empty.
            Exception: The store's error, if the invalidation failed.
        """
        await self._handle.invalidate(resource)

    async def purge(self) -> int:
        """Invalidate everything this handle covers and remove it from the store.

        Removal only reclaims store memory: after `invalidate()` alone, no
        stale value can be read.

        A store that cannot remove values by prefix, as `MemcachedStore`
        cannot, only invalidates: the values expire by their TTL. The cache
        logs a warning the first time.

        Returns:
            The number of values removed: 0 on a store that cannot remove
            values by prefix.

        Raises:
            Exception: The store's error, if the purge failed.
        """
        return await self._handle.purge()
