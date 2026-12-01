"""Checks made when a limit is defined, so that a mistake never waits for a request."""

import inspect
from collections.abc import Callable, Sequence
from typing import Final

from paceapi.rates import Rate

_MISSING_KEY_POLICIES: Final[frozenset[object]] = frozenset({"error", "skip"})


def check_limit(
    rates: Sequence[object], *, key: object, cost: object, scope: object, on_missing_key: object
) -> None:
    """Refuse the arguments of a limit that could only fail on a request.

    The arguments are typed loosely on purpose: this guards callers the type
    checker never saw.

    Args:
        rates: What was passed as the rates.
        key: What was passed as the key.
        cost: What was passed as the cost.
        scope: What was passed as the scope.
        on_missing_key: What was passed as the policy for a missing key.

    Raises:
        TypeError: If an argument is of the wrong kind, or a dependency takes
            a parameter that has no type.
        ValueError: If an argument is of the right kind but out of range.
    """
    if not rates:
        msg = "limit() needs at least one rate, such as '100/minute'."
        raise TypeError(msg)
    for rate in rates:
        if not isinstance(rate, (Rate, str)) and not callable(rate):
            msg = (
                "A rate must be a Rate, text such as '100/minute', or a dependency that "
                f"returns the rates; got {rate!r}. Pass several rates as separate arguments."
            )
            raise TypeError(msg)
    sources = [rate for rate in rates if callable(rate)]
    if sources and len(rates) > 1:
        msg = (
            "A rate dependency must be passed on its own, not mixed with other "
            "rates. Have it return every rate that applies."
        )
        raise TypeError(msg)
    if key is not None and not callable(key):
        msg = f"key must be a callable that names the caller, such as client_ip; got {key!r}."
        raise TypeError(msg)
    check_cost(cost)
    check_scope(scope)
    check_missing_key_policy(on_missing_key)
    for what, dependency in (
        ("key", key),
        ("rate dependency", [*sources, None][0]),
        ("cost", cost),
    ):
        if callable(dependency):
            _check_parameters(what, dependency)


def check_missing_key_policy(on_missing_key: object) -> None:
    """Refuse a policy for a missing key that is not one of the two there are."""
    if on_missing_key not in _MISSING_KEY_POLICIES:
        msg = f"on_missing_key must be 'error' or 'skip', not {on_missing_key!r}."
        raise ValueError(msg)


def check_fits(cost: int, rates: Sequence[Rate]) -> None:
    """Refuse a cost that the tightest of some rates could never allow."""
    tightest = min(rates, key=lambda rate: rate.limit)
    if cost > tightest.limit:
        msg = (
            f"A cost of {cost} could never fit the rate {tightest}, so every request "
            "would be turned away."
        )
        raise ValueError(msg)


def check_cost(cost: object) -> None:
    """Refuse a cost that is not a whole number of at least zero, or a dependency."""
    if callable(cost):
        return
    if type(cost) is not int:
        msg = f"cost must be a whole number, or a dependency that returns one; got {cost!r}."
        raise TypeError(msg)
    if cost < 0:
        msg = f"cost must not be negative; got {cost!r}."
        raise ValueError(msg)


def check_scope(scope: object) -> None:
    """Refuse a scope that is not text, or is empty. `None` means a bucket per route."""
    if scope is None:
        return
    if not isinstance(scope, str):
        msg = f"scope must be text that names what the routes share; got {scope!r}."
        raise TypeError(msg)
    if not scope.strip():
        msg = "scope must not be empty; leave it out to keep a bucket per route."
        raise ValueError(msg)


def _check_parameters(what: str, dependency: Callable[..., object]) -> None:
    """Refuse a parameter that FastAPI would take for a query parameter by accident.

    FastAPI reads a parameter with neither a type nor a default as a required
    query parameter. For `lambda request: ...` that means every request is
    turned away with a 422, which is never what was meant.
    """
    for parameter in inspect.signature(dependency).parameters.values():
        untyped = parameter.annotation is parameter.empty and parameter.default is parameter.empty
        if untyped and parameter.kind not in {parameter.VAR_POSITIONAL, parameter.VAR_KEYWORD}:
            msg = (
                f"The {what} takes {parameter.name!r} with no type, so FastAPI would look for it "
                "in the query string and turn away every request without it. Give it a type, "
                "such as 'request: Request' for the request. A lambda cannot have one, so "
                "write a function."
            )
            raise TypeError(msg)
