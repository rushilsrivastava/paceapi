"""Keeping a route's response: what `Namespace.response` does.

Nothing here needs FastAPI. The request and the response are Starlette's,
which FastAPI hands to an endpoint that asks for them, and a plain
Starlette endpoint is handed the request anyway.
"""

import functools
from collections.abc import Sequence
from typing import Final, cast

from paceapi._headers import CREDENTIALS
from paceapi._signatures import evaluated
from paceapi.cache._checks import named, yes_or_no
from paceapi.cache._declared import Entity, Key, chosen, keyed, one_entity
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
    client_ttl: float | None,
    shared: bool,
    private: bool,
    vary: Sequence[str],
    methods: Sequence[str],
) -> EndpointDecorator:
    """Make the decorator that `Namespace.response` returns.

    Raises:
        TypeError: If an option is of the wrong kind, `methods` names a
            method with a body and there is no `key`, or `private` is set
            with `shared` or without `entity`.
        ValueError: If `client_ttl` is less than zero, `vary` names `*`,
            or `methods` names nothing.
    """
    named("resource", resource)
    one_entity(handle, entity)
    owned = _owned(handle, entity, shared=yes_or_no("shared", shared), private=private)
    varying, allowed = header_names(vary), methods_kept(methods, key)
    told = handle.backend.credentials
    said = Said(
        cache_control(private=False, client_ttl=whole(client_ttl)),
        private=False,
        varying=varying,
        allowed=allowed,
        credentials=CREDENTIALS if told is None else told,
        named=told is not None,
        shared=shared,
        owned=owned,
    )

    def decorate(given: object) -> AsyncFunction[..., object]:
        endpoint = a_function(given)
        owner: str = getattr(endpoint, "__name__", type(endpoint).__name__)
        own = evaluated(endpoint)
        an_endpoint(endpoint, own, owner)
        route = KeptRoute(
            handle,
            resource,
            endpoint,
            own,
            owner,
            entity_of=None if entity is None else chosen("entity", entity, own, owner),
            key_of=None if key is None else keyed(key, own, owner),
            keep=keep,
            said=said,
        )

        @functools.wraps(endpoint)
        async def wrapper(*args: object, **kwargs: object) -> object:
            return await route.answer(args, kwargs)

        vars(wrapper)["__signature__"] = route.hidden.signature
        vars(wrapper)[_ROUTE] = route
        return wrapper

    return cast("EndpointDecorator", decorate)


def _owned(handle: Handle, entity: Entity | None, *, shared: bool, private: object) -> bool:
    """Check `private=`: whether each response of a route is its entity's own.

    Raises:
        TypeError: If it is not `True` or `False`, is set together with
            `shared`, or is set on a route that does not say which entity
            a request is about.
    """
    if not yes_or_no("private", private):
        return False
    if shared:
        msg = (
            "shared=True and private=True cannot both be set: shared keeps one response for "
            "every caller, and private keeps one for each entity."
        )
        raise TypeError(msg)
    if entity is None:
        where = "" if handle.entity is None else ", to response() on the namespace itself"
        msg = (
            "private=True keeps one response for each entity, so the route has to say which "
            f"entity a request is about: pass entity=, such as entity=lambda user: user.id{where}."
        )
        raise TypeError(msg)
    return True


def route_of(endpoint: object) -> KeptRoute:
    """The route behind an endpoint that `response` decorated, for what answers in its place."""
    return cast("KeptRoute", vars(endpoint)[_ROUTE])
