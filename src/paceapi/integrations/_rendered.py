"""Making of what an endpoint returned the response FastAPI makes of it.

FastAPI calls an endpoint, and then makes a response of the value it
returned: validated against the route's response model, written with the
route's `response_model_*` settings, under the route's status code and
in its response class. `Namespace.response` stands between the two and
keeps the response, so it has to make the same one. What does the work
is FastAPI's own `serialize_response`, told what FastAPI's handler tells
it.

This module needs FastAPI. Nothing in paceapi imports it until a route of
FastAPI's returns a value to a decorated endpoint.
"""

import inspect
from collections.abc import Awaitable, Callable, Mapping
from typing import Final, cast

from fastapi.datastructures import DefaultPlaceholder
from fastapi.routing import APIRoute, serialize_response
from fastapi.utils import is_body_allowed_for_status_code
from starlette.requests import Request
from starlette.responses import Response

from paceapi.integrations._routes import route_scope

_TAKEN: Final = frozenset(inspect.signature(serialize_response).parameters)
"""What this FastAPI's `serialize_response` can be told. Newer ones take more."""

_serialize: Final = cast("Callable[..., Awaitable[object]]", serialize_response)
"""Called with what it takes here and no more, which a type checker cannot follow."""


def _settings(request: Request) -> APIRoute | None:
    """What says how a response is made of what the matched route's endpoint returned.

    That is the route. From FastAPI 0.137, a route that came with a router
    which was included in another is left as it was declared, and what it
    amounts to where it was included is recorded beside it: the response
    class can be the including router's. That record has the attributes
    read here, under the names the route has them.
    """
    scope = request.scope
    route: object = scope.get("route")
    extras: object = scope.get("fastapi")
    if isinstance(extras, Mapping):
        included = cast("Mapping[str, object]", extras).get("effective_route_context")
        if included is not None and getattr(included, "original_route", None) is route:
            route = included
    return cast("APIRoute", route) if hasattr(route, "response_field") else None


async def rendered(
    request: Request, made: object, out: Response, *, is_async: bool, owner: str
) -> Response | None:
    """Make of what an endpoint returned the response FastAPI would make of it.

    Args:
        request: The request, which says which route it matched.
        made: What the endpoint returned.
        out: The response FastAPI made for headers to be put on. A status
            code set on it is the response's.
        is_async: Whether the endpoint is async. What one that is not
            returned is validated in a thread, as FastAPI does: validating
            can read what a database loads late.
        owner: The endpoint's name, for FastAPI's error if the value is
            not what the route's response model says.

    Returns:
        The response, without what was put on `out`; or `None` if the
        request matched no route that says what to make.

    Raises:
        fastapi.exceptions.ResponseValidationError: If the value is not
            what the route's response model says. It is FastAPI's own
            error, as without the decorator.
    """
    route = _settings(request)
    if route is None:
        return None
    declared: object = route.response_class
    by_default = isinstance(declared, DefaultPlaceholder)
    kind: object = declared.value if isinstance(declared, DefaultPlaceholder) else declared
    field = route.response_field
    # Where it can, FastAPI has the model write JSON itself and sends the bytes.
    straight = "dump_json" in _TAKEN and by_default and field is not None
    more = {
        "dump_json": straight,
        "endpoint_ctx": {"function": owner, "path": route_scope(request)},
    }
    content = await _serialize(
        field=field,
        response_content=made,
        include=route.response_model_include,
        exclude=route.response_model_exclude,
        by_alias=route.response_model_by_alias,
        exclude_unset=route.response_model_exclude_unset,
        exclude_defaults=route.response_model_exclude_defaults,
        exclude_none=route.response_model_exclude_none,
        is_coroutine=is_async,
        **{name: value for name, value in more.items() if name in _TAKEN},
    )
    told: dict[str, object] = {}
    # FastAPI hands out a response with no status, and takes one that was set on it.
    status = cast("int | None", out.status_code) or route.status_code
    if status is not None:
        told["status_code"] = status
    if straight:
        kind, told["media_type"] = Response, "application/json"
    response = cast("Callable[..., Response]", kind)(content, **told)
    if not is_body_allowed_for_status_code(response.status_code):
        response.body = b""
    return response
