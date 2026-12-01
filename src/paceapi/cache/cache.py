"""A cache, and the namespaces its values are kept under."""

from collections.abc import Awaitable, Callable
from typing import final

from paceapi.cache._backend import Backend
from paceapi.cache._checks import an_instance, entity_text, named
from paceapi.cache._names import (
    Place,
    cache_token,
    entity_token,
    keys_under,
    namespace_token,
    place,
    resource_token,
)
from paceapi.cache._values import decode, encode, lifetime
from paceapi.clock import Clock
from paceapi.stores._names import part
from paceapi.stores.caching import CacheStore
from paceapi.stores.memory import MemoryStore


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

    Until values are typed, a value is kept as JSON: text, numbers, true and
    false, `None`, and lists and dictionaries of those.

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

    Raises:
        TypeError: If the store is a class instead of an instance, or an
            argument is of the wrong kind.
        ValueError: If the time to live is not more than zero and finite, or
            the prefix is empty.
    """

    def __init__(
        self,
        store: CacheStore | None = None,
        *,
        ttl: float | None = None,
        clock: Clock | None = None,
        prefix: str = "pace",
    ) -> None:
        an_instance("store", store)
        self._ttl = None if ttl is None else lifetime(ttl)
        chosen = MemoryStore() if store is None else store
        self._backend = Backend(chosen, clock, part(named("prefix", prefix)))

    def namespace(self, name: str, *, ttl: float | None = None) -> "Namespace":
        """Get the handle for a namespace. Getting it twice gives the same place.

        Args:
            name: The namespace's name, such as `"user"`.
            ttl: How many seconds to keep this namespace's values when the
                call does not say. Defaults to the cache's.

        Raises:
            TypeError: If the name is not text or the time to live is not a number.
            ValueError: If the name is empty, or the time to live is not
                more than zero and finite.
        """
        keep = self._ttl if ttl is None else lifetime(ttl)
        return Namespace(self._backend, named("namespace", name), None, ttl=keep)

    async def invalidate(self) -> None:
        """Make everything in this cache stale, in one step.

        Nothing is removed from the store. What was cached can no longer be
        read, and is replaced as values are set again or runs out its time.
        """
        await self._backend.replace(cache_token(self._backend.prefix))

    async def purge(self) -> int:
        """Invalidate everything in this cache, and remove it from the store.

        The removing is housekeeping, for when the room is wanted back:
        after `invalidate()` alone nothing stale can be read. It works
        through the store a batch at a time.

        Returns:
            How many values were removed.
        """
        await self.invalidate()
        return await self._backend.sweep(keys_under(self._backend.prefix))


@final
class Namespace:
    """The values of one namespace, or of one entity within it.

    Made by [`Cache.namespace`][paceapi.cache.cache.Cache.namespace], and
    narrowed to one entity by [`scope`][paceapi.cache.cache.Namespace.scope].
    A handle holds nothing itself, so it can be made once and shared, or
    made each time it is needed.
    """

    def __init__(
        self, backend: Backend, name: str, entity: str | None, *, ttl: float | None
    ) -> None:
        self._backend = backend
        self._name = name
        self._entity = entity
        self._ttl = ttl

    def __repr__(self) -> str:
        scope = "" if self._entity is None else f", scope={self._entity!r}"
        return f"Namespace({self._name!r}{scope})"

    def scope(self, entity: str | int) -> "Namespace":
        """Narrow the handle to one entity, such as one user.

        Args:
            entity: Which one, as text or a whole number: a user's id, say.

        Raises:
            TypeError: If the entity is neither, or this handle already has a scope.
            ValueError: If the entity is empty.
        """
        if self._entity is not None:
            msg = f"{self!r} already has a scope; call scope() on the namespace itself."
            raise TypeError(msg)
        return Namespace(self._backend, self._name, entity_text(entity), ttl=self._ttl)

    async def get(self, resource: str, default: object = None) -> object:
        """Get a value, or `default` if there is none.

        Args:
            resource: The value's name within this namespace or entity.
            default: What to return when nothing is cached under that name.

        Returns:
            The value, as a copy of its own: changing it changes nothing in
            the cache.
        """
        found, value, _ = await self._look(self._place(resource))
        return value if found else default

    async def set(self, resource: str, value: object, *, ttl: float | None = None) -> None:
        """Keep a value, replacing what was under that name.

        Args:
            resource: The value's name within this namespace or entity.
            value: The value. For now, something JSON can write.
            ttl: How many seconds to keep it. Defaults to the namespace's,
                and then to the cache's.

        Raises:
            TypeError: If no time to live was given anywhere, it is not a
                number, or the value cannot be kept as JSON.
            ValueError: If the time to live is not more than zero and finite.
        """
        where, keep = self._place(resource), self._keep("set", ttl)
        await self._backend.write(where, encode(value), seen=None, ttl=keep)

    async def delete(self, resource: str) -> None:
        """Remove one value, if it is there."""
        await self._backend.remove(self._place(resource))

    async def get_or_set(
        self, resource: str, make: Callable[[], Awaitable[object]], *, ttl: float | None = None
    ) -> object:
        """Get a value, making and keeping it first if there is none.

        Args:
            resource: The value's name within this namespace or entity.
            make: An async function of no arguments that makes the value.
                It is called only when nothing is cached. If it raises,
                nothing is kept and the error is the caller's.
            ttl: How many seconds to keep a value that had to be made.

        Returns:
            The value as the cache keeps it, whether it was found or made:
            a tuple that was made comes back as a list both times.

        Raises:
            TypeError: If no time to live was given anywhere, it is not a
                number, or what `make` returned cannot be kept as JSON.
            ValueError: If the time to live is not more than zero and finite.
        """
        where, keep = self._place(resource), self._keep("get_or_set", ttl)
        found, value, seen = await self._look(where)
        if found:
            return value
        made = encode(await make())
        # Written under the tokens seen before the value was made, so that
        # an invalidation in the meantime leaves it stale from the start.
        await self._backend.write(where, made, seen=seen, ttl=keep)
        return decode(made)

    async def invalidate(self, resource: str | None = None) -> None:
        """Make what is cached here stale, in one step.

        On a namespace that is everything in it, for every entity and for
        none. On a handle with a scope it is everything of that entity.
        With a resource it is that one resource. Nothing is removed from
        the store: what was cached can no longer be read.

        Args:
            resource: One resource to invalidate, or `None` for everything
                this handle covers.

        Raises:
            TypeError: If the resource is not text.
            ValueError: If the resource is empty.
        """
        prefix = self._backend.prefix
        if resource is not None:
            name = named("resource", resource)
            token = resource_token(prefix, self._name, self._entity, name)
        elif self._entity is not None:
            token = entity_token(prefix, self._name, self._entity)
        else:
            token = namespace_token(prefix, self._name)
        await self._backend.replace(token)

    async def purge(self) -> int:
        """Invalidate everything this handle covers, and remove it from the store.

        The removing is housekeeping, for when the room is wanted back:
        after `invalidate()` alone nothing stale can be read.

        Returns:
            How many values were removed.
        """
        await self.invalidate()
        under = keys_under(self._backend.prefix, self._name, self._entity)
        return await self._backend.sweep(under)

    async def _look(self, where: Place) -> tuple[bool, object, tuple[str, ...]]:
        """Whether a value is cached, the value, and the tokens as they are now."""
        data, seen = await self._backend.read(where)
        if data is not None:
            try:
                return True, decode(data), seen
            except ValueError:
                pass  # not something this cache wrote: as good as nothing
        return False, None, seen

    def _place(self, resource: str) -> Place:
        return place(self._backend.prefix, self._name, self._entity, named("resource", resource))

    def _keep(self, what: str, ttl: float | None) -> float:
        if ttl is not None:
            return lifetime(ttl)
        if self._ttl is None:
            msg = (
                f"{what}() needs to know how long to keep the value: pass ttl=, or give "
                "the namespace or the cache one."
            )
            raise TypeError(msg)
        return self._ttl
