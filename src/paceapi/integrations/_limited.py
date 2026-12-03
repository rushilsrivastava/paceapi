"""A rate limit on one Starlette endpoint: what `Limiter.limited` does."""

import functools
from collections.abc import Awaitable, Callable, Collection, Sequence
from typing import cast

from starlette.concurrency import run_in_threadpool
from starlette.responses import Response

from paceapi.integrations._checks import check_scope, failed_with
from paceapi.integrations._endpoints import connection_among, is_async_endpoint, named
from paceapi.integrations._limit import ConnectionLimit
from paceapi.keys import Key
from paceapi.policies import CountPolicy, MissingKeyPolicy
from paceapi.ratelimit.limiter import Limiter
from paceapi.rates import RateLike


def limited[**P](  # noqa: PLR0913 - the same independent options as a limit anywhere else
    limiter: Limiter,
    rates: Sequence[RateLike],
    *,
    key: Key,
    cost: int,
    scope: str | None,
    on_missing_key: MissingKeyPolicy,
    count: CountPolicy,
    failures: Collection[int] | None,
) -> Callable[[Callable[P, Response | Awaitable[Response]]], Callable[P, Awaitable[Response]]]:
    """Make the decorator that `Limiter.limited` returns."""
    limit = ConnectionLimit(
        limiter,
        rates,
        key=key,
        cost=cost,
        on_missing_key=on_missing_key,
        count=count,
        failures=failures,
    )
    check_scope(scope)

    def decorate(
        endpoint: Callable[P, Response | Awaitable[Response]],
    ) -> Callable[P, Awaitable[Response]]:
        name, bucket = named(endpoint, scope)
        if is_async_endpoint(endpoint):
            run = cast("Callable[P, Awaitable[Response]]", endpoint)
        else:
            # As Starlette would have run it, had it not been wrapped.
            run = functools.partial(run_in_threadpool, cast("Callable[P, Response]", endpoint))

        @functools.wraps(endpoint)
        async def limited_endpoint(*args: P.args, **kwargs: P.kwargs) -> Response:
            connection = connection_among(name, args, kwargs)
            counted = await limit.count(connection, bucket)
            if counted is None:
                return await run(*args, **kwargs)
            limit.record(connection, counted.decision)
            if not counted.decision.allowed:
                raise limit.denied(counted.decision)
            try:
                response = await run(*args, **kwargs)
            except Exception as error:
                await counted.finished(failed_with(error))
                raise
            # Typed as a response, but code the type checker never saw may
            # return something else, and must not fail after it has run.
            if isinstance(cast("object", response), Response):
                limit.describe(connection, response.headers, counted.decision)
                await counted.finished(response.status_code)
            return response

        return limited_endpoint

    return decorate
