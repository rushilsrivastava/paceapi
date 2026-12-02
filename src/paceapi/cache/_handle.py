"""One namespace, or one entity within it, as the cache's own code works with it."""

from collections.abc import Awaitable, Callable
from typing import final

from paceapi.cache._backend import About, Backend
from paceapi.cache._checks import named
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
class Handle:
    """What a [`Namespace`][paceapi.cache.namespace.Namespace] and the decorators are built on.

    Attributes:
        backend: The cache's store, and everything else its handles share.
        name: The namespace's name.
        entity: The entity within it, or `None`.
        how: How this namespace keeps its values.
    """

    def __init__(self, backend: Backend, name: str, entity: str | None, how: Keeping) -> None:
        self.backend = backend
        self.name = name
        self.entity = entity
        self.how = how

    def narrowed(self, entity: str) -> "Handle":
        """The same namespace, for one entity."""
        return Handle(self.backend, self.name, entity, self.how)

    def place(self, resource: str, arguments: str | None = None) -> Place:
        """Where a resource's value lives, or one of a cached function's for some arguments."""
        return place(
            self.backend.prefix, self.name, self.entity, named("resource", resource), arguments
        )

    def keep(self, what: str, ttl: float | None) -> float:
        """How long a call keeps a value for: what it says, or what the namespace says.

        Raises:
            TypeError: If neither says, or it is not a number.
            ValueError: If it is not more than zero and finite.
        """
        if ttl is not None:
            return lifetime(ttl)
        if self.how.ttl is None:
            msg = (
                f"{what}() needs to know how long to keep the value: pass ttl=, or give "
                "the namespace or the cache one."
            )
            raise TypeError(msg)
        return self.how.ttl

    async def look(self, where: Place, codec: Codec) -> tuple[bool, object, tuple[str, ...] | None]:
        """Whether a value is cached, the value, and the tokens as they are now."""
        data, seen = await self.backend.read(where)
        if data is not None:
            try:
                value = codec.unpack(data)
            except ValueError:
                pass  # kept by something else, or for another shape: as good as nothing
            except Exception as error:  # noqa: BLE001 - what cannot be read is a miss
                # Damaged, or a serializer that failed in a way of its own. Raising it
                # would make every read of this value an error until its time is up.
                self.backend.failed(where.about, "get", error, what="serializer")
            else:
                self.backend.tell(where.about, "hit")
                return True, value, seen
        self.backend.tell(where.about, "miss")
        return False, None, seen

    async def get_or_make(
        self, where: Place, codec: Codec, keep: float, make: Callable[[], Awaitable[object]]
    ) -> object:
        """Get a value, making and keeping it first if there is none."""
        found, value, seen = await self.look(where, codec)
        if found:
            return value

        async def load() -> bytes:
            made = codec.pack(await make())
            if seen is not None:
                # Written under the tokens seen before the value was made, so that an
                # invalidation in the meantime leaves it stale from the start. If the
                # store could not be read there are none to go by, and it is not kept.
                await self.backend.write(where, made, seen=seen, ttl=keep, must=False)
            return made

        # Whoever asks for the same value before this load is over waits for it. The
        # tokens are part of what "the same" means: someone who asks after an
        # invalidation saw other tokens, and is not handed what was loading before it.
        made, _ = await self.backend.flight.run((where.key, codec.stamp, seen), load)
        return codec.unpack(made)

    async def put(self, where: Place, data: bytes, keep: float) -> None:
        """Keep a value that has been written, in place of whatever was there."""
        # A value being loaded for this place right now was read before this one was
        # known. Renewing the token first leaves that one stale.
        await self.backend.replace(self._token(where.resource), where.about, "set")
        await self.backend.write(where, data, seen=None, ttl=keep, must=True)

    async def remove(self, where: Place) -> None:
        """Remove one value, and leave stale whatever is being loaded in its place."""
        await self.backend.replace(self._token(where.resource), where.about, "delete")
        await self.backend.remove(where)

    async def invalidate(self, resource: str | None) -> None:
        """Make one resource stale, or everything this handle covers."""
        about = (self.name, self.entity, resource)
        await self.backend.replace(self._token(resource), about, "invalidate")
        self.backend.tell(about, "invalidate")

    async def purge(self) -> int:
        """Invalidate everything this handle covers, and remove it from the store."""
        about: About = (self.name, self.entity, None)
        await self.backend.replace(self._token(None), about, "purge")
        under = keys_under(self.backend.prefix, self.name, self.entity)
        removed = await self.backend.sweep(under, about)
        self.backend.tell(about, "purge")
        return removed

    def _token(self, resource: str | None) -> str:
        """The token to replace for one resource, or for everything this handle covers."""
        prefix = self.backend.prefix
        if resource is not None:
            return resource_token(prefix, self.name, self.entity, named("resource", resource))
        if self.entity is not None:
            return entity_token(prefix, self.name, self.entity)
        return namespace_token(prefix, self.name)
