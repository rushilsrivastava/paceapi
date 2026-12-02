"""A namespace of a cache, or one entity within it: where values are got, set and invalidated."""

from collections.abc import Awaitable, Callable
from typing import final, overload

from paceapi.cache import decorators
from paceapi.cache._checks import entity_text
from paceapi.cache._handle import Handle


@final
class Namespace:
    """The values of one namespace, or of one entity within it.

    Made by [`Cache.namespace`][paceapi.cache.cache.Cache.namespace], and
    narrowed to one entity by [`scope`][paceapi.cache.namespace.Namespace.scope].
    A handle holds nothing itself, so it can be made once and shared, or
    made each time it is needed.
    """

    def __init__(self, handle: Handle) -> None:
        self._handle = handle

    def __repr__(self) -> str:
        scope = "" if self._handle.entity is None else f", scope={self._handle.entity!r}"
        return f"Namespace({self._handle.name!r}{scope})"

    def scope(self, entity: str | int) -> "Namespace":
        """Narrow the handle to one entity, such as one user.

        Args:
            entity: Which one, as text or a whole number: a user's id, say.

        Raises:
            TypeError: If the entity is neither, or this handle already has a scope.
            ValueError: If the entity is empty.
        """
        if self._handle.entity is not None:
            msg = f"{self!r} already has a scope; call scope() on the namespace itself."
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
        here = self._handle
        where, keep = here.place(resource), here.keep("set", ttl)
        await here.put(where, here.how.codec(type).pack(value), keep)

    async def delete(self, resource: str) -> None:
        """Remove one value, if it is there.

        A value that `get_or_set` is making for the same name at that moment
        is not kept either.

        Raises:
            Exception: Whatever the store raised, if it could not remove it.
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
            lock: Whether to make the value once across every process that
                shares the store, and not once in each: the store's lock
                is taken before `make` is called, and a process that does
                not get it waits up to the cache's `lock_wait` seconds for
                the value to appear before making it as well. For a value
                that is costly to make: on every miss it costs three more
                calls to the store, to take the lock, look again for the
                value, and let go.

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
        here = self._handle
        times = decorators.times(here, here.keep("get_or_set", ttl), lock=lock)
        return await here.get_or_make(here.place(resource), here.how.codec(type), times, make)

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
        await self._handle.invalidate(resource)

    async def purge(self) -> int:
        """Invalidate everything this handle covers, and remove it from the store.

        The removing is housekeeping, for when the room is wanted back:
        after `invalidate()` alone nothing stale can be read.

        Returns:
            How many values were removed.

        Raises:
            Exception: Whatever the store raised, if it could not do it.
        """
        return await self._handle.purge()

    def cached[**P, T](  # noqa: PLR0913 - each option is independent and keyword-only
        self,
        resource: str,
        *,
        scope: decorators.Scope | None = None,
        key: decorators.Key | None = None,
        ttl: float | None = None,
        type: type[object] | None = None,
        stale: float | None = None,
        refresh_after: float | None = None,
        lock: bool = False,
    ) -> Callable[[decorators.AsyncFunction[P, T]], decorators.AsyncFunction[P, T]]:
        """Cache what an async function returns, by its arguments.

        ```python
        @users.cached("orders", scope="user_id", ttl=300)
        async def load_orders(user_id: int, page: int = 1) -> list[Order]: ...
        ```

        The decorated function has the same arguments and returns the same
        type. A call with arguments it has seen returns what it kept, and
        callers that ask for the same missing value at the same moment
        share one call. Every argument counts, by name and with defaults
        filled in, so `f(1)` and `f(user_id=1)` are one call. Invalidating
        the resource covers every set of arguments.

        Args:
            resource: The name the values are kept under in this namespace.
            scope: Which entity a call's value belongs to: the name of an
                argument, or a function of the arguments it names. If it
                gives `None` the call skips the cache: nothing is read or
                kept, and observers are told `skip`. Leave it out on a
                handle that has a scope already, or for values that belong
                to no entity.
            key: What the key is made from, when it is not every argument:
                the names of those that count, or a function of the
                arguments it names. Needed when an argument is something
                like a database session, which cannot be part of a key.
            ttl: How many seconds to keep each value. Defaults to the
                namespace's, and then to the cache's.
            type: The type the values are kept and come back as. Defaults
                to what the function says it returns. `object`, or a
                function that does not say, keeps plain JSON.
            stale: For this many seconds after a value's time is up, it is
                still returned at once, and the function is called behind
                the call to replace it. One slow call is then made by
                nobody in particular, instead of by everyone who asks in
                the meantime.
            refresh_after: From this age in seconds, a value that is still
                in its time is returned and replaced the same way, so that
                one in steady use never runs out. Less than the time to
                live.
            lock: Whether the function is called once across every process
                that shares the store, as for
                [`get_or_set`][paceapi.cache.namespace.Namespace.get_or_set].
                With `stale` or `refresh_after`, one process replaces a
                value that is running out and the others leave it to it.

        A call behind is made after the call that set it off has returned,
        with that call's arguments. So with `stale` or `refresh_after` the
        function must not rely on anything that ends with a request, such
        as a database session that a dependency opened and has closed
        since: let it open what it needs itself.

        A call behind that fails is told to observers as a `refresh` error
        and logged, the value is left alone for a few seconds before it is
        tried again, and the old one goes on being returned until the
        store drops it. [`Cache.drain`][paceapi.cache.cache.Cache.drain]
        waits for the calls that are running behind.

        Raises:
            TypeError: If no time to live was given anywhere; and, when the
                function is decorated, if it is not async, `scope` or `key`
                names something that is not one of its arguments, or what
                it returns cannot be worked out or kept.
            ValueError: If the resource is empty, a time is not more than
                zero and finite, or `refresh_after` is not less than the
                time to live.
        """
        here = self._handle
        times = decorators.times(
            here, here.keep("cached", ttl), stale=stale, refresh_after=refresh_after, lock=lock
        )
        return decorators.cached(here, resource, scope=scope, key=key, times=times, kind=type)

    def invalidates[**P, T](
        self, resource: str | None = None, *, scope: decorators.Scope | None = None
    ) -> Callable[[decorators.AsyncFunction[P, T]], decorators.AsyncFunction[P, T]]:
        """Invalidate what is cached here whenever an async function returns.

        ```python
        @users.invalidates("orders", scope="user_id")
        async def place_order(user_id: int, order: Order) -> None: ...
        ```

        The function runs first. If it raises, nothing is invalidated.

        Args:
            resource: The resource to invalidate, or `None` for everything
                of the entity, or of the namespace when there is no scope.
            scope: Which entity the call was about, as for
                [`cached`][paceapi.cache.namespace.Namespace.cached]. If it
                gives `None`, nothing is invalidated and observers are told
                `skip`.

        Raises:
            TypeError: When the function is decorated, if it is not async
                or `scope` names something that is not one of its arguments.
            ValueError: If the resource is empty.
            Exception: When the function is called: whatever the store
                raised, if it could not invalidate. The function has run by
                then.
        """
        return decorators.invalidates(self._handle, resource, scope=scope)
