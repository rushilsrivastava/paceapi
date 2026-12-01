"""Checks on what a cache is given, made when it is given.

The arguments are typed loosely on purpose: these guard callers the type
checker never saw.
"""

import inspect
from collections.abc import Sequence

from paceapi.observe import CacheObserver

_STORE_METHODS = ("read", "write", "remove", "replace", "sweep")


def an_instance(what: str, value: object) -> None:
    """Refuse a class where an instance was meant.

    Raises:
        TypeError: If `value` is a class.
    """
    if isinstance(value, type):
        msg = f"{what} must be an instance, not a class; write {value.__name__}()."
        raise TypeError(msg)


def a_cache_store(store: object) -> None:
    """Refuse something that has not got the methods of a cache's store.

    A store that cannot be called fails on every read, and every read
    that fails is a miss: without this, the mistake would look like a
    cache that never has anything in it.

    Raises:
        TypeError: If one of the methods is missing.
    """
    missing = [name for name in _STORE_METHODS if not hasattr(store, name)]
    if missing:
        listed = " or ".join(filter(None, [", ".join(missing[:-1]), missing[-1]]))
        msg = (
            f"{type(store).__name__} cannot keep a cache's values: it has no {listed}. "
            "A cache's store has read, write, remove, replace and sweep, as MemoryStore has."
        )
        raise TypeError(msg)


def named(what: str, name: object) -> str:
    """Check the name of a namespace or a resource: text, and not empty.

    Raises:
        TypeError: If it is not text.
        ValueError: If it is empty or blank.
    """
    if not isinstance(name, str):
        msg = f"{what} must be text; got {name!r}."
        raise TypeError(msg)
    if not name.strip():
        msg = f"{what} must not be empty."
        raise ValueError(msg)
    return name


def entity_text(entity: object) -> str:
    """Check what a scope was given, and make it text.

    Raises:
        TypeError: If it is neither text nor a whole number.
        ValueError: If it is empty.
    """
    if isinstance(entity, bool) or not isinstance(entity, (str, int)):
        msg = f"scope must be text or a whole number; got {entity!r}."
        raise TypeError(msg)
    return named("scope", str(entity))


def plain_observers(observers: Sequence[CacheObserver]) -> tuple[CacheObserver, ...]:
    """Refuse an observer whose methods are async, which would never run.

    Raises:
        TypeError: If a method of an observer is async.
    """
    for observer in observers:
        for method in (observer.on_cache, observer.on_cache_error):
            if inspect.iscoroutinefunction(method):
                owner = type(observer).__name__
                msg = (
                    f"{owner}.{method.__name__} is async, but observers are called "
                    "synchronously and would never run. Make it a plain method."
                )
                raise TypeError(msg)
    return tuple(observers)
