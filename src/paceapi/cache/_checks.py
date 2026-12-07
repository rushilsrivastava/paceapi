"""Checks on what a cache is given, made when it is given.

The arguments are typed loosely on purpose: these guard callers the type
checker never saw.
"""

import inspect
import uuid
from collections.abc import Sequence
from typing import cast

from paceapi.keys import Key, address_alone, authenticated_user, parts
from paceapi.observe import CacheObserver

_STORE_METHODS = ("read", "write", "remove", "replace")
_SERIALIZER_PARTS = ("name", "fingerprint", "dumps", "loads")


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
    missing = _missing(store, _STORE_METHODS)
    if missing:
        msg = (
            f"{type(store).__name__} cannot keep a cache's values: it has no {missing}. "
            "A cache's store has read, write, remove and replace, as MemoryStore has."
        )
        raise TypeError(msg)


def a_serializer(serializer: object) -> None:
    """Refuse a class where a serializer was meant, and anything that is not one.

    Raises:
        TypeError: If it is a class, or has not got a serializer's parts.
    """
    an_instance("serializer", serializer)
    missing = _missing(serializer, _SERIALIZER_PARTS)
    if missing:
        msg = (
            f"{type(serializer).__name__} cannot write a cache's values: it has no {missing}. "
            "A serializer has name, fingerprint, dumps and loads, as JSONSerializer has."
        )
        raise TypeError(msg)


def whole(what: str, number: object) -> int:
    """Check a whole number.

    Raises:
        TypeError: If it is not one.
    """
    if isinstance(number, bool) or not isinstance(number, int):
        msg = f"{what} must be a whole number; got {number!r}."
        raise TypeError(msg)
    return number


def yes_or_no(what: str, value: object) -> bool:
    """Check a switch.

    Raises:
        TypeError: If it is not `True` or `False`.
    """
    if not isinstance(value, bool):
        msg = f"{what} must be True or False; got {value!r}."
        raise TypeError(msg)
    return value


def _missing(value: object, names: tuple[str, ...]) -> str:
    """Which of these names a value has not got, as words, or nothing if it has them all."""
    missing = [name for name in names if not hasattr(value, name)]
    return " or ".join(filter(None, [", ".join(missing[:-1]), *missing[-1:]]))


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
    """Check what an entity was given, and make it text.

    A UUID is its usual text, so one given as a UUID and the same one
    given as text are one entity.

    Raises:
        TypeError: If it is not text, a whole number or a UUID.
        ValueError: If it is empty.
    """
    return named("entity", _written(entity))


def entity_or_nobody(entity: object) -> str | None:
    """The entity a call is about, as text, or `None` for a call that is about nobody.

    What picks a call's entity out of its arguments gives `None` for
    nobody. Text that is empty or blank is nobody too: an ID that came in
    with a request is whatever its sender wrote, and a space there is not
    an error of the app's. The text is what the entity is kept under, as
    `entity_text` makes it.

    Raises:
        TypeError: If it is not text, a whole number or a UUID.
    """
    if entity is None:
        return None
    text = _written(entity)
    return text if text.strip() else None


def _written(entity: object) -> str:
    if isinstance(entity, bool) or not isinstance(entity, (str, int, uuid.UUID)):
        msg = f"entity must be text, a whole number or a UUID; got {entity!r}."
        raise TypeError(msg)
    return str(entity)


def a_caller_key(given: object) -> Key | None:
    """Refuse what cannot say who a request is from.

    Raises:
        TypeError: If it is not something to call, could name a caller by
            an address and nothing more, or is `authenticated_user`, which
            names a user by a display name where it finds no identity.
    """
    if given is None:
        return None
    if not callable(given):
        msg = f"caller must be a key, a function that returns who a request is from; got {given!r}."
        raise TypeError(msg)
    key = cast("Key", given)
    if address_alone(key):
        msg = (
            "caller must say who a request is from, and an address does not say who: everyone "
            "behind it would be sent the first one's response. Use a key that names the user, "
            "and that does not fall back to an address for whoever it names nobody for, as "
            "first_of(..., client_ip) does."
        )
        raise TypeError(msg)
    if any(part is authenticated_user for part in parts(key)):
        msg = (
            "caller cannot be authenticated_user: it names a user by `display_name` when the "
            "user's class has no `identity`, and two users may share a display name. Use a "
            "key of your own that returns what identifies one user and no other, such as the "
            "ID your sign-in gives."
        )
        raise TypeError(msg)
    return key


def plain_observers(observers: Sequence[CacheObserver]) -> tuple[CacheObserver, ...]:
    """Refuse an observer whose methods are async, which would never run.

    Raises:
        TypeError: If a method of an observer is async.
    """
    watching = tuple(observers)  # gone through once, in case it can be gone through only once
    for observer in watching:
        for name, method in (
            ("on_cache", observer.on_cache),
            ("on_cache_error", observer.on_cache_error),
        ):
            if inspect.iscoroutinefunction(method):
                owner = type(observer).__name__
                msg = (
                    f"{owner}.{name} is async, but observers are called "
                    "synchronously and would never run. Make it a plain method."
                )
                raise TypeError(msg)
    return watching
