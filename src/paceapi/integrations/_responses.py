"""Keeping a route's response: what `Namespace.response` does.

Nothing here needs FastAPI. The request and the response are Starlette's,
which FastAPI hands to an endpoint that asks for them, and a plain
Starlette endpoint is handed the request anyway. Only a cache's `caller`
key that names dependencies needs FastAPI, which resolves them.
"""

import functools
from collections.abc import Sequence
from dataclasses import replace
from typing import Final, cast

from paceapi._headers import CREDENTIALS
from paceapi._signatures import evaluated
from paceapi.cache._checks import yes_or_no
from paceapi.cache._declared import Entity, Key, chosen, keyed, one_entity, read_by
from paceapi.cache._decorators import AsyncFunction, EndpointDecorator
from paceapi.cache._handle import Handle
from paceapi.cache._values import for_clients
from paceapi.integrations._caller_key import CallerKey
from paceapi.integrations._kept_responses import Said
from paceapi.integrations._kept_route import KeptRoute
from paceapi.integrations._response_options import (
    a_function,
    a_resource,
    an_endpoint,
    header_names,
    methods_kept,
    named_after,
)

_ROUTE: Final = "__pace_route__"
"""Where a decorated endpoint keeps the route that answers for it."""


def response(  # noqa: PLR0913 - each option is independent and keyword-only
    handle: Handle,
    resource: str | None,
    *,
    entity: Entity | None,
    key: Key | None,
    keep: float,
    client_ttl: float | None,
    shared: bool,
    vary: Sequence[str],
    methods: Sequence[str],
) -> EndpointDecorator:
    """Make the decorator that `Namespace.response` returns.

    Raises:
        TypeError: If an option is of the wrong kind, or `methods` names a
            method with a body and there is no `key`.
        ValueError: If `client_ttl` is less than zero, `vary` names `*`,
            or `methods` names nothing.
    """
    given = None if resource is None else a_resource(resource)
    one_entity(handle, entity)
    varying, allowed = header_names(vary), methods_kept(methods, key)
    told = handle.backend.credentials
    time = for_clients(client_ttl)
    said = Said(
        handle.how.client_ttl if time is None else time,
        private=False,
        varying=varying,
        allowed=allowed,
        credentials=CREDENTIALS if told is None else told,
        named=told is not None,
        shared=yes_or_no("shared", shared),
    )
    # One response for everyone is nobody's own: who a request is from is not asked.
    asks = None if said.shared else handle.backend.caller

    def decorate(decorated: object) -> AsyncFunction[..., object]:
        endpoint = a_function(decorated)
        owner: str = getattr(endpoint, "__name__", type(endpoint).__name__)
        own = evaluated(endpoint)
        an_endpoint(endpoint, own, owner)
        entity_of = None if entity is None else chosen("entity", entity, own, owner)
        route = KeptRoute(
            handle,
            named_after(endpoint) if given is None else given,
            endpoint,
            own,
            owner,
            entity_of=entity_of,
            key_of=None if key is None else keyed(key, own, owner),
            keep=keep,
            # What a key reads is not known to be in the URL, where a client could see it.
            said=replace(said, picked_by=None if key is not None else read_by(entity)),
            caller=None if asks is None else CallerKey(asks, owner),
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
