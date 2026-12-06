"""Functions whose results are cached, and functions that make cached results out of date.

These are what [`Namespace.cached`][paceapi.cache.namespace.Namespace.cached]
and [`Namespace.invalidates`][paceapi.cache.namespace.Namespace.invalidates]
do. A call's arguments are laid out by name, and the entity and the key are
worked out from them and from nothing else.
"""

import functools
from collections.abc import Callable, Coroutine
from typing import Never, Protocol, cast, overload

from paceapi._signatures import evaluated, unread
from paceapi.cache._checks import entity_or_nobody, named, yes_or_no
from paceapi.cache._declared import (
    Entity,
    Key,
    async_function,
    chosen,
    codec_for,
    keyed,
    one_entity,
)
from paceapi.cache._handle import Handle, Times
from paceapi.cache._keys import arguments
from paceapi.cache._values import seconds

__all__ = [
    "AsyncFunction",
    "EndpointDecorator",
    "Entity",
    "Key",
    "cached",
    "invalidates",
    "times",
]

type AsyncFunction[**P, T] = Callable[P, Coroutine[object, object, T]]
"""An async function, which is what the decorators take and what they give back."""


class EndpointDecorator(Protocol):
    """What [`Namespace.response`][paceapi.cache.namespace.Namespace.response] returns.

    It takes an endpoint, async or not, and gives back an async function
    that takes what the endpoint took.
    """

    @overload
    def __call__[**P, T](
        self, endpoint: Callable[P, Coroutine[object, Never, T]], /
    ) -> AsyncFunction[P, T]: ...
    @overload
    def __call__[**P, T](self, endpoint: Callable[P, T], /) -> AsyncFunction[P, T]: ...


def cached[**P, T](  # noqa: PLR0913 - each option is independent and keyword-only
    handle: Handle,
    resource: str,
    *,
    entity: Entity | None,
    key: Key | None,
    times: Times,
    kind: type[object] | None,
) -> Callable[[AsyncFunction[P, T]], AsyncFunction[P, T]]:
    """Make the decorator that `Namespace.cached` returns."""
    named("resource", resource)
    one_entity(handle, entity)

    def decorate(function: AsyncFunction[P, T]) -> AsyncFunction[P, T]:
        owner = async_function("cached", function)
        qualname: object = getattr(function, "__qualname__", None)
        if isinstance(function, functools.partial) or not isinstance(qualname, str):
            msg = f"cached() needs an async function with a distinct __qualname__, not {owner}."
            raise TypeError(msg)
        signature = unread(function)
        # Read with its annotations, so that an argument named as the entity is checked
        # whichever way its type was written.
        entity_of = None if entity is None else chosen("entity", entity, evaluated(function), owner)
        key_of = keyed(key, signature, owner)
        codec = codec_for(handle, function, owner, kind)
        # A resource can have more than one function, and what one of them made must
        # never be handed out by another that happens to take the same arguments.
        itself = f"{function.__module__}.{qualname}"

        @functools.wraps(function)
        async def wrapper(*args: P.args, **kwargs: P.kwargs) -> T:
            given = arguments(signature, args, kwargs)
            target = handle
            if entity_of is not None:
                entity = entity_or_nobody(entity_of(given))
                if entity is None:
                    # Nobody to keep it for. Kept under a placeholder, it would be
                    # handed to the next caller who has no entity either.
                    handle.backend.tell((handle.name, None, resource), "skip")
                    return await function(*args, **kwargs)
                target = handle.narrowed(entity)
            where = target.place(resource, itself, key_of(given))
            made = await target.get_or_make(where, codec, times, lambda: function(*args, **kwargs))
            return cast("T", made)

        return wrapper

    return decorate


def times(
    handle: Handle,
    keep: float,
    *,
    stale: float | None = None,
    refresh_after: float | None = None,
    lock: object = False,
) -> Times:
    """Check when a value runs out and is made again, and whether it is made under a lock.

    Raises:
        TypeError: If a time is not a number, `lock` is not `True` or
            `False`, or a lock is asked for and the store has none.
        ValueError: If a time is not more than zero and finite, or
            `refresh_after` is not less than the time to live.
    """
    if yes_or_no("lock", lock):
        handle.backend.locks.must_exist()
    early = None if refresh_after is None else seconds("refresh_after", refresh_after)
    if early is not None and early >= keep:
        msg = (
            f"refresh_after must be less than the time to live ({keep:g} seconds), or the "
            f"value is gone before it is that old; got {early:g}."
        )
        raise ValueError(msg)
    return Times(keep, 0.0 if stale is None else seconds("stale", stale), early, lock=bool(lock))


def invalidates[**P, T](
    handle: Handle, resource: str | None, *, entity: Entity | None
) -> Callable[[AsyncFunction[P, T]], AsyncFunction[P, T]]:
    """Make the decorator that `Namespace.invalidates` returns."""
    if resource is not None:
        named("resource", resource)
    one_entity(handle, entity)

    def decorate(function: AsyncFunction[P, T]) -> AsyncFunction[P, T]:
        owner = async_function("invalidates", function)
        signature = evaluated(function)
        entity_of = None if entity is None else chosen("entity", entity, signature, owner)

        @functools.wraps(function)
        async def wrapper(*args: P.args, **kwargs: P.kwargs) -> T:
            # Whose it is is worked out first. Found wanting afterwards, the function
            # would have made its change and nothing would be invalidated.
            target: Handle | None = handle
            if entity_of is not None:
                entity = entity_or_nobody(entity_of(arguments(signature, args, kwargs)))
                target = None if entity is None else handle.narrowed(entity)
            result = await function(*args, **kwargs)
            if target is None:
                # Whatever a call with no entity read was never kept either.
                handle.backend.tell((handle.name, None, resource), "skip")
            else:
                # The change has been made. A caller that is cancelled now must not
                # take the invalidation with it, or the old value would be served on.
                await handle.backend.finish(target.invalidate(resource))
            return result

        # With its annotations read where they were written: a route that changes
        # something is such a function, and FastAPI before 0.117 reads text
        # annotations against the module of the function it is handed.
        vars(wrapper)["__signature__"] = signature
        return wrapper

    return decorate
