"""FastAPI integration: rate limits as dependencies, and their 429 in OpenAPI.

This module requires FastAPI. It is imported when `Limiter.limit()` is
first called, so the rest of paceapi works without FastAPI installed.
"""

import inspect
from collections.abc import Collection, Sequence
from typing import cast

from paceapi.integrations._checks import check_fits, check_limit, failure_statuses
from paceapi.integrations._dependencies import Metered, OnlyFailures, RateLimit, key_parameters
from paceapi.integrations._openapi import too_many
from paceapi.keys import Key
from paceapi.policies import CountPolicy, MissingKeyPolicy
from paceapi.ratelimit.limiter import (
    CostSource,
    Limiter,
    MeterDependency,
    RateLimitDependency,
    RateSource,
)
from paceapi.rates import Rate, RateLike, as_rate

__all__ = [
    "too_many_requests",
]


def rate_limit(  # noqa: PLR0913 - mirrors Limiter.limit, whose options are independent
    limiter: Limiter,
    rates: Sequence[RateLike | RateSource],
    *,
    key: Key,
    cost: int | CostSource,
    scope: str | None,
    on_missing_key: MissingKeyPolicy,
    count: CountPolicy = "all",
    failures: Collection[int] | None = None,
) -> RateLimitDependency:
    """Build the dependency behind `Limiter.limit()`.

    Everything that can be checked without a request is checked here, so a
    mistake in a limit fails when the app is defined.

    Args:
        limiter: The limiter that counts.
        rates: The rates to enforce, or one dependency that returns them.
        key: Who each request is counted against.
        cost: How much each request counts for, or a dependency that returns it.
        scope: A name for one bucket shared by every route this limit is
            attached to, or `None` for a bucket per route.
        on_missing_key: What to do when the key returns `None`.
        count: `"all"` to count every request, `"failures"` to count only
            those that end in an error.
        failures: The statuses that are failures, or `None` for any error.

    Returns:
        A callable for `Depends(...)`. It resolves to the decision.

    Raises:
        TypeError: If no rate is given, an argument is of the wrong kind, a
            rate dependency is mixed with other rates, or a dependency takes
            a parameter that has no type.
        ValueError: If the cost is negative or could never fit the rates,
            the scope is empty, or `on_missing_key` is not a known policy.
        InvalidRateError: If a rate given as text cannot be read.
    """
    check_limit(rates, key=key, cost=cost, scope=scope, on_missing_key=on_missing_key)
    statuses = failure_statuses(count, failures)
    sources = [rate for rate in rates if not isinstance(rate, (str, Rate))]
    fixed = tuple(as_rate(rate) for rate in rates if isinstance(rate, (str, Rate)))
    if fixed and not callable(cost):
        check_fits(cost, fixed)
    kind = RateLimit if statuses is None else OnlyFailures
    return kind(
        limiter,
        sources[0] if sources else fixed,
        key=key,
        cost=cost,
        scope=scope,
        skip_missing_key=on_missing_key == "skip",
        statuses=statuses or frozenset(),
    )


def meter(
    limiter: Limiter,
    rates: Sequence[RateLike | RateSource],
    *,
    key: Key,
    scope: str | None,
    on_missing_key: MissingKeyPolicy,
) -> MeterDependency:
    """Build the dependency behind `Limiter.meter()`.

    Args:
        limiter: The limiter that counts.
        rates: The rates to count against, or one dependency that returns them.
        key: Who is counted.
        scope: A name for one bucket shared across routes, or `None` for a
            bucket per route.
        on_missing_key: What to do when the key returns `None`.

    Returns:
        A callable for `Depends(...)`. It resolves to the request's meter.

    Raises:
        TypeError: If no rate is given or an argument is of the wrong kind.
        ValueError: If the scope is empty or `on_missing_key` is not a known policy.
        InvalidRateError: If a rate given as text cannot be read.
    """
    check_limit(rates, key=key, cost=1, scope=scope, on_missing_key=on_missing_key)
    sources = [rate for rate in rates if not isinstance(rate, (str, Rate))]
    fixed = tuple(as_rate(rate) for rate in rates if isinstance(rate, (str, Rate)))
    return Metered(
        limiter,
        sources[0] if sources else fixed,
        key=key,
        scope=scope,
        skip_missing_key=on_missing_key == "skip",
    )


def too_many_requests(*limiters: Limiter) -> dict[int | str, dict[str, object]]:
    """Describe a rate limit's 429 response for the app's OpenAPI document.

    FastAPI cannot infer from a dependency that a route may return 429, so
    declare it where the limit is, with FastAPI's own `responses` argument:

    ```python
    limit = Depends(limiter.limit("100/minute"))
    router = APIRouter(dependencies=[limit], responses=too_many_requests(limiter))
    ```

    It works the same way on one route and on the app. On the app it
    documents every route, which is what a limit in
    [`RateLimitMiddleware`][paceapi.integrations.starlette.RateLimitMiddleware] needs.

    Args:
        *limiters: The limiters whose limits can reject a request. The
            response is documented with the headers their header styles
            send, as well as `Retry-After`. Each style is called with a
            sample request, rejected at a rate of `1/minute`.

    Returns:
        A mapping with the single key 429, to pass as `responses` or to
        merge with the responses a route documents itself.

    Raises:
        TypeError: If no limiter is given, or an argument is not a
            `Limiter`.
    """
    if not limiters:
        msg = "too_many_requests() needs at least one limiter, to know which headers a 429 has."
        raise TypeError(msg)
    for limiter in limiters:
        if not isinstance(cast("object", limiter), Limiter):
            msg = f"too_many_requests() takes limiters; got {limiter!r}."
            raise TypeError(msg)
    return {429: too_many(limiters)}


def keys_signature(keys: Sequence[Key]) -> inspect.Signature:
    """Describe several keys to FastAPI as dependencies to resolve.

    Used by [`first_of`][paceapi.keys.first_of] and
    [`combine`][paceapi.keys.combine].

    Args:
        keys: The keys, in order.

    Returns:
        A signature with one keyword-only parameter per key, named `key0`,
        `key1` and so on. A key that takes a `Request` has one more before
        it, for a check that it is asked about a request.
    """
    return inspect.Signature(
        [each for index, key in enumerate(keys) for each in key_parameters(index, key)]
    )
