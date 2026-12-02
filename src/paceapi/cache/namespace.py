"""A namespace of a cache, or one entity within it: where values are got, set and invalidated."""

from collections.abc import Awaitable, Callable
from typing import final, overload

from paceapi.cache._backend import About, Backend
from paceapi.cache._checks import entity_text, named
from paceapi.cache._names import (
    Place,
    entity_token,
    keys_under,
    namespace_token,
    place,
    resource_token,
)
from paceapi.cache._values import Codec, Keeping, lifetime


@final
class Namespace:
    """The values of one namespace, or of one entity within it.

    Made by [`Cache.namespace`][paceapi.cache.cache.Cache.namespace], and
    narrowed to one entity by [`scope`][paceapi.cache.namespace.Namespace.scope].
    A handle holds nothing itself, so it can be made once and shared, or
    made each time it is needed.
    """

    def __init__(self, backend: Backend, name: str, entity: str | None, how: Keeping) -> None:
        self._backend = backend
        self._name = name
        self._entity = entity
        self._how = how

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
        return Namespace(self._backend, self._name, entity_text(entity), self._how)

    @overload
    async def get(self, resource: str, default: object = None) -> object: ...
    @overload
    async def get[T](self, resource: str, *, type: type[T]) -> T | None: ...
    @overload
    async def get[T, D](self, resource: str, default: D, *, type: type[T]) -> T | D: ...
    async def get(
        self, resource: str, default: object = None, *, type: type[object] | None = None
    ) -> object:
        """Get a value, or `default` if there is none.

        Args:
            resource: The value's name within this namespace or entity.
            default: What to return when nothing is cached under that name.
            type: The type the value was set with, which it comes back as.
                A value set with another type, or with none, is not found.

        Returns:
            The value, as a copy of its own: changing it changes nothing in
            the cache.

        Raises:
            TypeError: If the serializer cannot keep values of that type.
        """
        found, value, _ = await self._look(self._place(resource), self._how.codec(type))
        return value if found else default

    async def set(
        self,
        resource: str,
        value: object,
        *,
        ttl: float | None = None,
        type: type[object] | None = None,
    ) -> None:
        """Keep a value, replacing what was under that name.

        A value that `get_or_set` is making for the same name at that moment
        is not kept: it was worked out before this one was known.

        Args:
            resource: The value's name within this namespace or entity.
            value: The value: something the namespace's serializer can
                write. For JSON with no type, that is text, numbers, true
                and false, `None`, and lists and dictionaries of those.
            ttl: How many seconds to keep it. Defaults to the namespace's,
                and then to the cache's.
            type: The type to keep the value as, such as `Profile` or
                `list[Profile]`. It is then got with the same type, and
                comes back as it: with none, a dictionary's whole-number
                keys come back as text and a tuple as a list.

        Raises:
            TypeError: If no time to live was given anywhere, it is not a
                number, or the serializer cannot write the value or it is
                not of the type given.
            ValueError: If the time to live is not more than zero and finite.
            Exception: Whatever the store raised, if it could not keep the
                value. What was there before may then still be served.
        """
        where, keep = self._place(resource), self._keep("set", ttl)
        data = self._how.codec(type).pack(value)
        # A value being loaded for this place right now was read before this
        # one was known. Renewing the token first leaves that one stale.
        await self._backend.replace(self._token(resource), where.about, "set")
        await self._backend.write(where, data, seen=None, ttl=keep, must=True)

    async def delete(self, resource: str) -> None:
        """Remove one value, if it is there.

        A value that `get_or_set` is making for the same name at that moment
        is not kept either.

        Raises:
            Exception: Whatever the store raised, if it could not remove it.
        """
        where = self._place(resource)
        await self._backend.replace(self._token(resource), where.about, "delete")
        await self._backend.remove(where)

    @overload
    async def get_or_set(
        self, resource: str, make: Callable[[], Awaitable[object]], *, ttl: float | None = None
    ) -> object: ...
    @overload
    async def get_or_set[T](
        self,
        resource: str,
        make: Callable[[], Awaitable[T]],
        *,
        ttl: float | None = None,
        type: type[T],
    ) -> T: ...
    async def get_or_set(
        self,
        resource: str,
        make: Callable[[], Awaitable[object]],
        *,
        ttl: float | None = None,
        type: type[object] | None = None,
    ) -> object:
        """Get a value, making and keeping it first if there is none.

        Args:
            resource: The value's name within this namespace or entity.
            make: An async function of no arguments that makes the value.
                It is called only when nothing is cached, and once however
                many callers ask for the same missing value at that
                moment: the others wait, and get what it made. It runs in a
                task of its own, which is cancelled when nobody is left
                waiting for it. If it raises, nothing is kept and the error
                goes to everyone who waited.
            ttl: How many seconds to keep a value that had to be made.
            type: The type `make` returns, which the value is kept and
                comes back as.

        Returns:
            The value as the cache keeps it, whether it was found or made:
            a copy of the declared type, or with JSON and no type, a list
            where a tuple was made. A store that fails changes nothing
            here: the value is made and returned.

        Raises:
            TypeError: If no time to live was given anywhere, it is not a
                number, or the serializer cannot write what `make`
                returned or it is not of the type given.
            ValueError: If the time to live is not more than zero and finite.
        """
        where, keep = self._place(resource), self._keep("get_or_set", ttl)
        codec = self._how.codec(type)
        found, value, seen = await self._look(where, codec)
        if found:
            return value

        async def load() -> bytes:
            made = codec.pack(await make())
            if seen is not None:
                # Written under the tokens seen before the value was made, so that an
                # invalidation in the meantime leaves it stale from the start. If the
                # store could not be read there are none to go by, and it is not kept.
                await self._backend.write(where, made, seen=seen, ttl=keep, must=False)
            return made

        # Whoever asks for the same value before this load is over waits for it. The
        # tokens are part of what "the same" means: someone who asks after an
        # invalidation saw other tokens, and is not handed what was loading before it.
        made, _ = await self._backend.flight.run((where.key, codec.stamp, seen), load)
        return codec.unpack(made)

    async def invalidate(self, resource: str | None = None) -> None:
        """Make what is cached here stale, in one step.

        On a namespace that is everything in it, for every entity and for
        none. On a handle with a scope it is everything of that entity.
        With a resource it is that one resource: on a handle without a
        scope, the one that belongs to no entity, and not every entity's
        resource of that name. Nothing is removed from the store: what was
        cached can no longer be read.

        Args:
            resource: One resource to invalidate, or `None` for everything
                this handle covers.

        Raises:
            TypeError: If the resource is not text.
            ValueError: If the resource is empty.
            Exception: Whatever the store raised, if it could not do it.
        """
        about = (self._name, self._entity, resource)
        await self._backend.replace(self._token(resource), about, "invalidate")
        self._backend.tell(about, "invalidate")

    async def purge(self) -> int:
        """Invalidate everything this handle covers, and remove it from the store.

        The removing is housekeeping, for when the room is wanted back:
        after `invalidate()` alone nothing stale can be read.

        Returns:
            How many values were removed.

        Raises:
            Exception: Whatever the store raised, if it could not do it.
        """
        about: About = (self._name, self._entity, None)
        await self._backend.replace(self._token(None), about, "purge")
        under = keys_under(self._backend.prefix, self._name, self._entity)
        removed = await self._backend.sweep(under, about)
        self._backend.tell(about, "purge")
        return removed

    async def _look(
        self, where: Place, codec: Codec
    ) -> tuple[bool, object, tuple[str, ...] | None]:
        """Whether a value is cached, the value, and the tokens as they are now."""
        data, seen = await self._backend.read(where)
        if data is not None:
            try:
                value = codec.unpack(data)
            except ValueError:
                pass  # kept by something else, or for another shape: as good as nothing
            except Exception as error:  # noqa: BLE001 - what cannot be read is a miss
                # Damaged, or a serializer that failed in a way of its own. Raising it
                # would make every read of this value an error until its time is up.
                self._backend.failed(where.about, "get", error, what="serializer")
            else:
                self._backend.tell(where.about, "hit")
                return True, value, seen
        self._backend.tell(where.about, "miss")
        return False, None, seen

    def _token(self, resource: str | None) -> str:
        """The token to replace for one resource, or for everything this handle covers."""
        prefix = self._backend.prefix
        if resource is not None:
            return resource_token(prefix, self._name, self._entity, named("resource", resource))
        if self._entity is not None:
            return entity_token(prefix, self._name, self._entity)
        return namespace_token(prefix, self._name)

    def _place(self, resource: str) -> Place:
        return place(self._backend.prefix, self._name, self._entity, named("resource", resource))

    def _keep(self, what: str, ttl: float | None) -> float:
        if ttl is not None:
            return lifetime(ttl)
        if self._how.ttl is None:
            msg = (
                f"{what}() needs to know how long to keep the value: pass ttl=, or give "
                "the namespace or the cache one."
            )
            raise TypeError(msg)
        return self._how.ttl
