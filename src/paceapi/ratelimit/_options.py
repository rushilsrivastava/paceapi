"""Checks on a limiter's options, made when it is created."""

import inspect
from collections.abc import Sequence
from typing import Final

from paceapi.observe import Observer

_POLICIES: Final[frozenset[str]] = frozenset({"allow", "deny", "raise"})


def check_options(
    store: object,
    fallback: object,
    algorithm: object,
    on_store_error: str,
    observers: Sequence[Observer],
) -> None:
    """Refuse configuration that could only fail, or fail silently, at request time.

    The arguments are typed loosely on purpose: this guards callers the type
    checker never saw.
    """
    for name, value in (("store", store), ("fallback", fallback), ("algorithm", algorithm)):
        if isinstance(value, type):
            msg = f"{name} must be an instance, not a class; write {value.__name__}()."
            raise TypeError(msg)
    if on_store_error not in _POLICIES:
        msg = f"on_store_error must be 'allow', 'deny' or 'raise', not {on_store_error!r}."
        raise ValueError(msg)
    for observer in observers:
        for method in (observer.on_decision, observer.on_store_error):
            if inspect.iscoroutinefunction(method):
                owner = type(observer).__name__
                msg = (
                    f"{owner}.{method.__name__} is async, but observers are called "
                    "synchronously and would never run. Make it a plain method."
                )
                raise TypeError(msg)
