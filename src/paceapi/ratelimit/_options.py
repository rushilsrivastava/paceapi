"""Checks on what a limiter is given: its options when it is made, and each call's arguments."""

import inspect
import math
from collections.abc import Sequence
from typing import Final

from paceapi.observe import LimiterObserver

_POLICIES: Final[frozenset[str]] = frozenset({"allow", "deny", "raise"})

_LARGEST_COST: Final = 2**53
"""Costs above this are counted as this. It is where whole numbers stop being
exact in the arithmetic of the algorithms, and far beyond any real rate."""


def check_options(
    store: object,
    fallback: object,
    algorithm: object,
    on_store_error: str,
    observers: Sequence[LimiterObserver],
) -> None:
    """Refuse configuration that could only fail, or fail silently, at request time.

    The arguments are typed loosely on purpose: this guards callers the type
    checker never saw.
    """
    for name, value in (("store", store), ("fallback", fallback), ("algorithm", algorithm)):
        _an_instance(name, value)
    for name, value in (("store", store), ("fallback", fallback)):
        if value is not None:
            _counts(name, value)
    if on_store_error not in _POLICIES:
        msg = f"on_store_error must be 'allow', 'deny' or 'raise', not {on_store_error!r}."
        raise ValueError(msg)
    for observer in observers:
        for name, method in (
            ("on_decision", observer.on_decision),
            ("on_store_error", observer.on_store_error),
        ):
            if inspect.iscoroutinefunction(method):
                owner = type(observer).__name__
                msg = (
                    f"{owner}.{name} is async, but observers are called "
                    "synchronously and would never run. Make it a plain method."
                )
                raise TypeError(msg)


def a_store(store: object) -> None:
    """Refuse, as the store a limiter is given later, what could not count for it.

    Raises:
        TypeError: If it is a class, or has no `apply`.
    """
    _an_instance("store", store)
    _counts("store", store)


def _an_instance(name: str, value: object) -> None:
    if isinstance(value, type):
        msg = f"{name} must be an instance, not a class; write {value.__name__}()."
        raise TypeError(msg)


def _counts(name: str, value: object) -> None:
    # Left to the first request, a missing `apply` would be a store error, and a store
    # error lets the request through.
    if not callable(getattr(value, "apply", None)):
        msg = (
            f"{name} must be a limiter's store, as MemoryStore and RedisStore are; "
            f"{type(value).__name__} has no apply."
        )
        raise TypeError(msg)


def check_kinds(algorithm: object, header_style: object) -> None:
    """Refuse an algorithm, or a header style, that is not one.

    A name where an algorithm goes, or `False` where a header style does,
    is taken by Python and fails every request that reaches a limit.
    """
    if algorithm is not None and not callable(getattr(algorithm, "step", None)):
        msg = f"algorithm must be an algorithm, as TokenBucket() is; got {algorithm!r}."
        raise TypeError(msg)
    if isinstance(header_style, type):
        msg = f"header_style must be an instance, not a class; write {header_style.__name__}()."
        raise TypeError(msg)
    if header_style is not None and not callable(getattr(header_style, "headers", None)):
        msg = f"header_style must be a header style, or None for no headers; got {header_style!r}."
        raise TypeError(msg)


def seconds(name: str, value: object) -> float | None:
    """Check a length of time given as an option: a positive number, or `None` for none.

    The value is typed loosely on purpose: this guards callers the type
    checker never saw.
    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        msg = f"{name} must be a number of seconds or None, not {value!r}."
        raise TypeError(msg)
    if not (value > 0 and math.isfinite(value)):
        msg = f"{name} must be more than zero and finite, or None to turn it off; got {value!r}."
        raise ValueError(msg)
    return float(value)


def whole_cost(cost: object) -> int:
    """Check a cost, and bring one that no rate could allow down to a size that counts.

    This happens before any store is asked. A cost often comes from the
    request, and a store that chokes on it would look like a store that is
    down, which lets requests through.
    """
    if isinstance(cost, bool) or not isinstance(cost, int):
        msg = f"cost must be a whole number, not {cost!r}."
        raise TypeError(msg)
    if cost < 0:
        msg = f"cost must not be negative; got {cost!r}."
        raise ValueError(msg)
    return min(cost, _LARGEST_COST)


def yes_or_no(value: object) -> bool:
    """Check a switch: `True` or `False`, and nothing that only counts as one.

    Read out of a setting, `"no"` is text and counts as true, and a setting
    that is missing is a `None` that counts as false.
    """
    if not isinstance(value, bool):
        msg = f"enabled must be True or False; got {value!r}."
        raise TypeError(msg)
    return value


def scope_text(scope: object) -> str:
    """Read the scope of a count, where `None` is none, as the text its bucket is named by.

    Raises:
        TypeError: If it is neither text nor `None`.
        ValueError: If it is empty.
    """
    if scope is None:
        return ""
    if not isinstance(scope, str):
        msg = (
            f"scope must be a string or None, not {type(scope).__name__}; "
            "convert it first, for example with str()."
        )
        raise TypeError(msg)
    if not scope.strip():
        msg = "scope must not be empty; leave it out, or pass None, for a count with no scope."
        raise ValueError(msg)
    return scope


def check_text(**parts: object) -> None:
    """Make sure the key and scope are strings, and say so plainly if not."""
    for name, value in parts.items():
        if not isinstance(value, str):
            msg = (
                f"{name} must be a string, not {type(value).__name__}; "
                "convert it first, for example with str()."
            )
            raise TypeError(msg)
