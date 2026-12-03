"""Keeping a route's response: what `Namespace.response` does.

Nothing here needs FastAPI. The request and the response are Starlette's,
which FastAPI hands to an endpoint that asks for them, and a plain
Starlette endpoint is handed the request anyway.
"""

import functools
from collections.abc import Sequence
from typing import Final, cast

from starlette.responses import Response

from paceapi._signatures import evaluated
from paceapi.cache._checks import named
from paceapi.cache._declared import Entity, Key, chosen, keyed, one_entity, returned, typed
from paceapi.cache._decorators import AsyncFunction, EndpointDecorator
from paceapi.cache._handle import Handle
from paceapi.cache._http import cache_control
from paceapi.integrations._kept_responses import Said
from paceapi.integrations._kept_route import KeptRoute
from paceapi.integrations._response_options import (
    a_function,
    an_endpoint,
    header_names,
    methods_kept,
    not_for_anyone,
    whole,
)

_ROUTE: Final = "__pace_route__"
"""Where a decorated endpoint keeps the route that answers for it."""


def response(  # noqa: PLR0913 - each option is independent and keyword-only
    handle: Handle,
    resource: str,
    *,
    entity: Entity | None,
    key: Key | None,
    keep: float,
    kind: type[object] | None,
    client_ttl: float | None,
    private: bool,
    shared: bool,
    vary: Sequence[str],
    methods: Sequence[str],
) -> EndpointDecorator:
    """Make the decorator that `Namespace.response` returns.

    Raises:
        TypeError: If an option is of the wrong kind, `methods` names a
            method with a body and there is no `key`, or the responses
            are private and nothing tells one user's from another's.
        ValueError: If `client_ttl` is less than zero, `vary` names `*`,
            or `methods` names nothing.
    """
    named("resource", resource)
    one_entity(handle, entity)
    varying, allowed = header_names(vary), methods_kept(methods, key)
    told_apart = entity is not None or key is not None or handle.entity is not None
    outside = not_for_anyone(private=private, shared=shared, told_apart=told_apart, varying=varying)
    said = Said(
        cache_control(private=private, client_ttl=whole(client_ttl)),
        private=private,
        varying=varying,
        allowed=allowed,
        outside=outside,
    )

    def decorate(given: object) -> AsyncFunction[..., object]:
        endpoint = a_function(given)
        owner: str = getattr(endpoint, "__name__", type(endpoint).__name__)
        own = evaluated(endpoint)
        an_endpoint(endpoint, own, owner)
        declared = typed(kind) if kind is not None else returned(endpoint, owner)
        if isinstance(declared, type) and issubclass(declared, Response):
            declared = None  # the endpoint builds its responses, and their bytes are kept
        route = KeptRoute(
            handle,
            resource,
            endpoint,
            own,
            owner,
            entity_of=None if entity is None else chosen("entity", entity, own, owner),
            key_of=None if key is None else keyed(key, own, owner),
            keep=keep,
            kind=declared,
            said=said,
        )

        @functools.wraps(endpoint)
        async def wrapper(*args: object, **kwargs: object) -> object:
            return await route.answer(args, kwargs)

        vars(wrapper)["__signature__"] = route.hidden.signature
        vars(wrapper)[_ROUTE] = route
        return wrapper

    return cast("EndpointDecorator", decorate)


def route_of(endpoint: object) -> KeptRoute:
    """The route behind an endpoint that `response` decorated, for what answers in its place."""
    return cast("KeptRoute", vars(endpoint)[_ROUTE])
