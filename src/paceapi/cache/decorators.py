"""Functions whose results are cached, and functions that make cached results out of date.

These are what [`Namespace.cached`][paceapi.cache.namespace.Namespace.cached]
and [`Namespace.invalidates`][paceapi.cache.namespace.Namespace.invalidates]
do. A call's arguments are laid out by name, and the scope and the key are
worked out from them and from nothing else.
"""

import functools
import inspect
import typing
from collections.abc import Callable, Coroutine, Mapping, Sequence
from typing import cast

from paceapi.cache._checks import entity_text, named, yes_or_no
from paceapi.cache._handle import Handle, Times
from paceapi.cache._keys import arguments, encoded
from paceapi.cache._values import Codec, seconds

type Scope = str | Callable[..., str | int | None]
"""Which entity a call is about: the name of an argument, or a function of some."""

type Key = str | Sequence[str] | Callable[..., object]
"""What a call's key is made from: names of arguments, or a function of some."""

type AsyncFunction[**P, T] = Callable[P, Coroutine[object, object, T]]
"""An async function, which is what the decorators take and what they give back."""

type _Chosen = Callable[[Mapping[str, object]], object]


def cached[**P, T](  # noqa: PLR0913 - each option is independent and keyword-only
    handle: Handle,
    resource: str,
    *,
    scope: Scope | None,
    key: Key | None,
    times: Times,
    kind: type[object] | None,
) -> Callable[[AsyncFunction[P, T]], AsyncFunction[P, T]]:
    """Make the decorator that `Namespace.cached` returns."""
    named("resource", resource)
    _one_scope(handle, scope)

    def decorate(function: AsyncFunction[P, T]) -> AsyncFunction[P, T]:
        owner = _async_function("cached", function)
        signature = inspect.signature(function)
        entity_of = None if scope is None else _chosen("scope", scope, signature, owner)
        key_of = _key(key, signature, owner)
        codec = _codec(handle, function, owner, kind)
        # A resource can have more than one function, and what one of them made must
        # never be handed out by another that happens to take the same arguments.
        itself = f"{function.__module__}.{function.__qualname__}"

        @functools.wraps(function)
        async def wrapper(*args: P.args, **kwargs: P.kwargs) -> T:
            given = arguments(signature, args, kwargs)
            target = handle
            if entity_of is not None:
                entity = entity_of(given)
                if entity is None:
                    # Nobody to keep it for. Kept under a placeholder, it would be
                    # handed to the next caller who has no entity either.
                    handle.backend.tell((handle.name, None, resource), "skip")
                    return await function(*args, **kwargs)
                target = handle.narrowed(entity_text(entity))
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
    handle: Handle, resource: str | None, *, scope: Scope | None
) -> Callable[[AsyncFunction[P, T]], AsyncFunction[P, T]]:
    """Make the decorator that `Namespace.invalidates` returns."""
    if resource is not None:
        named("resource", resource)
    _one_scope(handle, scope)

    def decorate(function: AsyncFunction[P, T]) -> AsyncFunction[P, T]:
        owner = _async_function("invalidates", function)
        signature = inspect.signature(function)
        entity_of = None if scope is None else _chosen("scope", scope, signature, owner)

        @functools.wraps(function)
        async def wrapper(*args: P.args, **kwargs: P.kwargs) -> T:
            # Whose it is is worked out first. Found wanting afterwards, the function
            # would have made its change and nothing would be invalidated.
            target: Handle | None = handle
            if entity_of is not None:
                entity = entity_of(arguments(signature, args, kwargs))
                target = None if entity is None else handle.narrowed(entity_text(entity))
            result = await function(*args, **kwargs)
            if target is None:
                # Whatever a call with no entity read was never kept either.
                handle.backend.tell((handle.name, None, resource), "skip")
            else:
                # The change has been made. A caller that is cancelled now must not
                # take the invalidation with it, or the old value would be served on.
                await handle.backend.finish(target.invalidate(resource))
            return result

        return wrapper

    return decorate


def _codec(
    handle: Handle, function: Callable[..., object], owner: str, kind: type[object] | None
) -> Codec:
    """What writes and reads a function's values: as the type it returns, or the one given."""
    if kind is not None:
        return handle.how.codec(_typed(kind))
    try:
        return handle.how.codec(_returned(function, owner))
    except ImportError as error:
        msg = (
            f"{error} {owner}() says what it returns, and its values are kept as that type. "
            "Pass type=object to keep them as plain JSON instead."
        )
        raise ImportError(msg) from None


def _one_scope(handle: Handle, scope: object) -> None:
    if handle.entity is not None and scope is not None:
        msg = (
            "This handle already has a scope, so there is nothing for scope= to say. "
            "Decorate with the namespace itself to work the scope out from the arguments."
        )
        raise TypeError(msg)


def _async_function(what: str, function: object) -> str:
    """Refuse what is not an async function, and give the function's name for messages."""
    owner = getattr(function, "__qualname__", type(function).__name__).rpartition(".")[2]
    if not inspect.iscoroutinefunction(function):
        msg = f"{what}() is for async functions, and {owner} is not one."
        raise TypeError(msg)
    return owner


def _chosen(what: str, given: object, signature: inspect.Signature, owner: str) -> _Chosen:
    """Make what picks a scope, or a key, out of a call's arguments.

    Raises:
        TypeError: If it names something that is not an argument of the function.
    """
    if isinstance(given, str):
        _an_argument(what, "names", given, signature, owner)
        return lambda arguments: arguments[given]
    if callable(given):
        wanted = tuple(inspect.signature(given).parameters)
        for name in wanted:
            _an_argument(what, "takes", name, signature, owner)
        return lambda arguments: given(**{name: arguments[name] for name in wanted})
    expected = {
        "scope": "the name of an argument or a function of arguments",
        "key": "names of arguments or a function of arguments",
    }
    msg = f"{what} must be {expected[what]} of {owner}(); got a {type(given).__name__}."
    raise TypeError(msg)


def _an_argument(what: str, how: str, name: str, signature: inspect.Signature, owner: str) -> None:
    if name not in signature.parameters:
        msg = f"{what} {how} {name!r}, which is not an argument of {owner}()."
        raise TypeError(msg)


def _key(
    key: Key | None, signature: inspect.Signature, owner: str
) -> Callable[[Mapping[str, object]], str]:
    """Make what writes a call's key from its arguments.

    Every argument counts unless `key` chooses. Each is written under its
    name, so a refusal can say which one it was.
    """
    if key is None or isinstance(key, str) or not callable(key):
        names = None if key is None else (key,) if isinstance(key, str) else _names(key, owner)
        for name in names or ():
            _an_argument("key", "names", name, signature, owner)

        def by_name(given: Mapping[str, object]) -> str:
            chosen = given if names is None else {name: given[name] for name in names}
            return "".join(
                encoded(name, what="a name")
                + encoded(value, what=f"the argument {name!r} of {owner}()")
                for name, value in sorted(chosen.items())
            )

        return by_name
    made = _chosen("key", key, signature, owner)

    def by_function(given: Mapping[str, object]) -> str:
        return encoded(made(given), what=f"what key= made for {owner}()")

    return by_function


def _names(key: object, owner: str) -> tuple[str, ...]:
    """The names a key was given as, if that is what it was given as."""
    what = type(key).__name__
    if isinstance(key, Sequence):
        names = cast("Sequence[object]", key)
        if all(isinstance(name, str) for name in names):
            return tuple(cast("Sequence[str]", names))
    msg = f"key must be names of arguments or a function of arguments of {owner}(); got a {what}."
    raise TypeError(msg)


def _returned(function: Callable[..., object], owner: str) -> type[object] | None:
    """The type a function says it returns, or `None` if it does not say.

    Raises:
        TypeError: If it says so in a way that cannot be worked out here.
    """
    try:
        hints = typing.get_type_hints(function, include_extras=True)
    except Exception as error:
        # An annotation is code, and can fail in any way code can: most often a name
        # that exists only for a type checker.
        msg = (
            f"what {owner}() returns cannot be worked out ({type(error).__name__}: {error}). "
            "Say it with type=."
        )
        raise TypeError(msg) from error
    return _typed(hints.get("return"))


def _typed(kind: object) -> type[object] | None:
    """A declared type, or `None` for one that says nothing: none at all, `object` or `Any`."""
    return None if kind is None or kind is object or kind is typing.Any else cast("type", kind)
