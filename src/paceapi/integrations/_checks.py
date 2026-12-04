"""Checks made when a limit is defined, so that a mistake never waits for a request."""

from collections.abc import Callable, Collection, Sequence
from typing import Final, cast

from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect
from starlette.websockets import WebSocketDisconnect

from paceapi._signatures import unread
from paceapi.ratelimit.exceeded import RateLimitExceeded
from paceapi.rates import Rate

_MISSING_KEY_POLICIES: Final[frozenset[object]] = frozenset({"raise", "skip"})
_FIRST_ERROR: Final = 400
_TOO_MANY_REQUESTS: Final = 429

UNHANDLED: Final = 500
"""The status of the response to an error that nothing handled."""
_LAST_STATUS: Final = 599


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
    sources = [rate for rate in rates if not isinstance(rate, (Rate, str))]
    if sources and len(rates) > 1:
        msg = (
            "A rate dependency must be passed on its own, not mixed with other "
            "rates. Have it return every rate that applies."
        )
        raise TypeError(msg)
    check_key(key)
    if not callable(key):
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


def check_key(key: object) -> None:
    """Refuse `None` as a rate limit's key: a rate limit counts against someone.

    Raises:
        TypeError: If the key is `None`.
    """
    if key is None:
        msg = (
            "key cannot be None: a rate limit counts each request against a caller. Leave key "
            "out to count by the caller's address, or pass a key of your own."
        )
        raise TypeError(msg)


def check_missing_key_policy(on_missing_key: object) -> None:
    """Refuse a policy for a missing key that is not one of the two there are."""
    if on_missing_key not in _MISSING_KEY_POLICIES:
        msg = f"on_missing_key must be 'raise' or 'skip', not {on_missing_key!r}."
        raise ValueError(msg)


def failure_statuses(count: object, failures: object) -> frozenset[int] | None:
    """Read the two options that say which requests a limit counts.

    Returns:
        `None` if every request counts. Otherwise the statuses that make a
        response a failure, where the empty set stands for any status of
        400 or above other than 429.

    Raises:
        TypeError: If `failures` is not a collection of whole numbers.
        ValueError: If `count` is not a known choice, `failures` is given
            without `count="failures"`, or a status is not an error status.
    """
    if count not in {"all", "failures"}:
        msg = f"count must be 'all' or 'failures', not {count!r}."
        raise ValueError(msg)
    if failures is None:
        return None if count == "all" else frozenset()
    if count == "all":
        msg = "failures only means something with count='failures'."
        raise ValueError(msg)
    if isinstance(failures, str) or not isinstance(failures, Collection):
        msg = f"failures must be a set of statuses, such as {{401, 403}}; got {failures!r}."
        raise TypeError(msg)
    statuses = frozenset(cast("Collection[object]", failures))
    if not statuses:
        msg = "failures needs at least one status, such as {401, 403}; leave it out for any error."
        raise ValueError(msg)
    for status in statuses:
        if type(status) is not int:
            msg = f"failures must hold statuses as whole numbers; got {status!r}."
            raise TypeError(msg)
        if not _FIRST_ERROR <= status <= _LAST_STATUS:
            msg = f"failures must hold error statuses, 400 to 599; got {status}."
            raise ValueError(msg)
    return cast("frozenset[int]", statuses)


def is_failure(status: int | None, statuses: frozenset[int]) -> bool:
    """Whether a request that ended with a status failed, given what `failure_statuses` read.

    Unless the statuses are listed, a 429 is not a failure: being told to
    slow down, by this limit or another, is not the caller getting it wrong.
    No status at all is how `failed_with` says an error is nobody's failure.
    """
    if status is None:
        return False
    if statuses:
        return status in statuses
    return status >= _FIRST_ERROR and status != _TOO_MANY_REQUESTS


def failed_with(error: Exception) -> int | None:
    """The status an error that escaped an endpoint counts as.

    Returns:
        The status of an `HTTPException`, and 500 for anything else, which
        is what an error nothing handles is answered with. `None` if the
        error is nobody's failure: the request was turned away by another
        limit, or its caller went away.
    """
    if isinstance(error, (RateLimitExceeded, ClientDisconnect, WebSocketDisconnect)):
        return None
    if isinstance(error, HTTPException):
        return error.status_code
    return UNHANDLED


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
    for parameter in unread(dependency).parameters.values():
        untyped = parameter.annotation is parameter.empty and parameter.default is parameter.empty
        if untyped and parameter.kind not in {parameter.VAR_POSITIONAL, parameter.VAR_KEYWORD}:
            msg = (
                f"The {what} takes {parameter.name!r} with no type, so FastAPI would look for it "
                "in the query string and turn away every request without it. Give it a type, "
                "such as 'request: Request' for the request. A lambda cannot have one, so "
                "write a function."
            )
            raise TypeError(msg)
