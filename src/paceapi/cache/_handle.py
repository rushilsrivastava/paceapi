"""One namespace, or one entity within it, as the cache's own code works with it."""

from collections.abc import Awaitable, Callable
from dataclasses import KW_ONLY, dataclass
from typing import NamedTuple, final

from paceapi.cache._backend import Backend, Flying
from paceapi.cache._checks import named
from paceapi.cache._names import (
    Place,
    entity_token,
    keys_under,
    lock_name,
    namespace_token,
    place,
    resource_token,
)
from paceapi.cache._once import made_again, made_once
from paceapi.cache._values import Codec, Keeping, Unwritten, lifetime


def _written(codec: Codec, value: object) -> bytes | Unwritten:
    """Write a value a function made, or say that the serializer would not.

    The error is handed on, not raised. A load is shared by everyone who
    asks for its value meanwhile, and one of them may be a load behind a
    call, which tells an observer whether the function or the serializer
    failed. Raised, the two could not be told apart by whoever did not
    begin the load.
    """
    try:
        return codec.pack(value)
    except Exception as error:  # noqa: BLE001 - raised by whoever waits, or told to the observers
        return Unwritten(error)


def _kept(made: bytes | Unwritten) -> bytes:
    """What a load made, as it is kept.

    Raises:
        Exception: Whatever the serializer raised, if it would not write the value.
    """
    if isinstance(made, Unwritten):
        raise made.error
    return made


class Found(NamedTuple):
    """What looking for a value came to.

    Attributes:
        there: Whether there was one.
        value: The value.
        seen: The tokens as they are now, or `None` if the store could not be read.
        fresh_for: How many seconds it has before its time is up. Zero or
            less for one that is being served past its time.
    """

    there: bool
    value: object
    seen: tuple[str, ...] | None
    fresh_for: float


@final
@dataclass(frozen=True, slots=True)
class Times:
    """How long a value that has to be made is kept, and when it is made again.

    Attributes:
        keep: Its time to live, in seconds.
        stale: How many seconds past that it may be served while another is made.
        refresh_after: The age, in seconds, from which another is made
            behind it although its time is not up, or `None`.
        lock: Whether the store's lock is taken while it is made, so that
            one process at a time makes it.
    """

    keep: float
    stale: float = 0.0
    refresh_after: float | None = None
    _: KW_ONLY
    lock: bool = False

    def due(self, fresh_for: float, spread: Callable[[float], float]) -> bool:
        """Whether a value with this long left of its time should be made again behind.

        Args:
            fresh_for: How many seconds the value has before its time is up.
            spread: What takes a random part of the jitter off a length of
                time, so that values of one age are not all made again at
                the same moment.
        """
        if fresh_for <= 0:
            return True
        if self.refresh_after is None:
            return False
        return self.keep - fresh_for >= spread(self.refresh_after)

    def kept_for(self, spread: Callable[[float], float]) -> float:
        """How long the store is to keep a value that has just been made.

        A value that is made again at an age is kept for its whole time:
        its age is told from how long it has left, so kept for less it
        would look old from the start. The jitter is on the age instead.
        """
        return (self.keep if self.refresh_after is not None else spread(self.keep)) + self.stale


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

    def place(self, resource: str, *within: str) -> Place:
        """Where a resource's value lives, or one of a cached function's for some arguments."""
        about = named("resource", resource)
        return place(
            self.backend.prefix, self.name, self.entity, about, within, release=self.how.release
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

    async def look(self, where: Place, codec: Codec, stale: float = 0.0) -> "Found":
        """Look for a value, and say what was found.

        Args:
            where: The value's place.
            codec: What reads it.
            stale: How long past its time the value was kept to be served.
        """
        on = self.backend.enabled
        data, seen, left = await self.backend.read(where)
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
                self.backend.tell(where.about, "hit" if left > stale else "stale")
                return Found(True, value, seen, left - stale)  # noqa: FBT003 - what was found
        self.backend.tell(where.about, "miss" if on else "skip")
        return Found(False, None, seen, 0.0)  # noqa: FBT003 - as above

    async def get_or_make(
        self, where: Place, codec: Codec, times: "Times", make: Callable[[], Awaitable[object]]
    ) -> object:
        """Get a value, making and keeping it first if there is none."""

        async def keep(seen: tuple[str, ...] | None) -> bytes | Unwritten:
            made = _written(codec, await make())
            if seen is not None and isinstance(made, bytes):
                # Written under the tokens seen before the value was made, so that an
                # invalidation in the meantime leaves it out of date and it is not
                # kept. If the store could not be read there are none to go by.
                life = times.kept_for(self.how.spread)
                await self.backend.write(where, made, seen=seen, ttl=life, must=False)
            return made

        found = await self.look(where, codec, times.stale)
        if found.seen is None:
            # The store could not be read. Without the tokens there is no telling this
            # question from one asked before an invalidation, so nobody else's load
            # will do: this caller makes the value for itself, as with no cache at all.
            return codec.unpack(_kept(await keep(None)))
        seen = found.seen
        # Whoever asks for the same value before a load is over waits for it. The tokens
        # are part of what "the same" means: someone who asks after an invalidation saw
        # other tokens, and is not handed what was loading before it.
        flying = (where.key, codec.stamp, seen)

        async def load() -> bytes | Unwritten:
            if not times.lock:
                return await keep(seen)
            return await made_once(self.backend, where, codec, seen, keep)

        async def again() -> bytes | Unwritten:
            if not times.lock:
                return await keep(seen)
            return await made_again(
                self.backend,
                where,
                codec,
                seen,
                keep,
                due=lambda left: times.due(left - times.stale, self.how.spread),
            )

        if not found.there:
            made, _ = await self.backend.flight.run(flying, load)
            return codec.unpack(_kept(made))
        if (
            times.due(found.fresh_for, self.how.spread)
            and flying not in self.backend.refreshing
            and self.backend.may_refresh(where.key)
        ):
            # Noted before the task is begun: everyone else served this value in the
            # meantime finds it being seen to, and begins nothing.
            self.backend.refreshing.add(flying)
            lock = lock_name(where, seen) if times.lock else ""
            self.backend.spawn(self._behind(where, flying, again, lock))
        return found.value

    async def _behind(
        self,
        where: Place,
        flying: Flying,
        load: Callable[[], Awaitable[bytes | Unwritten]],
        lock: str,
    ) -> None:
        """Make a value again behind the call that was served the one running out.

        Nobody is waiting for this, so nobody can be handed its error: it
        is told to the observers. `lock` names the store's lock to make it
        under, and is empty for none. A process that does not get the lock
        leaves the value to the one that did, and for a while does not ask
        again. The load may be one a caller began, which this one joined:
        what it comes to says whether the serializer failed, whoever began it.
        """
        held: str | None = ""
        try:
            if not self.backend.enabled:
                return  # turned off since: what was made would not be kept
            if lock:
                held = await self.backend.locks.acquire(where.about, lock)
                if held is None:
                    self.backend.put_off(where.key)
                    return
            made, _ = await self.backend.flight.run(flying, load)
            if isinstance(made, Unwritten):
                self.backend.not_refreshed(where, made.error, "serializer")
        except Exception as error:  # noqa: BLE001 - told, and the old value goes on
            self.backend.not_refreshed(where, error, "function")
        finally:
            self.backend.refreshing.discard(flying)
            if held:
                await self.backend.finish(self.backend.locks.release(where.about, lock, held))

    async def put(self, where: Place, data: bytes, keep: float) -> None:
        """Keep a value that has been written, in place of whatever was there."""
        # A value being loaded for this place right now was read before this one was
        # known. Renewing the resource's token in the same step leaves that one out of
        # date, so it is not kept when it arrives.
        renew = self._token(where.resource)
        await self.backend.write(where, data, seen=None, ttl=keep, must=True, renew=renew)

    async def remove(self, where: Place) -> None:
        """Remove one value, and leave out of date whatever is being loaded in its place."""
        await self.backend.remove(where, self._token(where.resource))

    async def invalidate(self, resource: str | None) -> None:
        """Make one resource stale, or everything this handle covers."""
        about = (self.name, self.entity, resource)
        done = await self.backend.replace(self._token(resource), about, "invalidate")
        self.backend.tell(about, "invalidate" if done else "skip")

    async def purge(self) -> int:
        """Invalidate everything this handle covers, and remove it from the store."""
        self.backend.must_sweep()
        about = (self.name, self.entity, None)
        if not await self.backend.replace(self._token(None), about, "purge"):
            self.backend.tell(about, "skip")
            return 0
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
