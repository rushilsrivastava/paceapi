"""Naming the route a request matched, so each route keeps its own bucket."""

import re
from collections.abc import Mapping
from typing import Final, cast

from starlette.requests import HTTPConnection

_PARAMETER: Final = re.compile(r"{(\w+)(?::\w+)?}")
"""A parameter in a path as it is declared, such as `{item_id}` or `{item_id:int}`."""


def route_scope(connection: HTTPConnection) -> str:
    """Name the route a request matched.

    The name is built from the route's path as it was declared, never from the
    path that was requested. `/items/1` and `/items/2` are one route and share
    a bucket, and a caller cannot make new buckets by varying the path.

    Args:
        connection: The request or WebSocket.

    Returns:
        The method and the route's whole path, such as
        `"GET /v1/items/{item_id}"`.
    """
    scope = connection.scope
    method = scope.get("method", "WEBSOCKET")
    template = _template(scope)
    if template is None:
        return f"{method} {scope.get('path', '')}"
    return f"{method} {_mount(scope, template)}{template}"


def matched(scope: Mapping[str, object]) -> object:
    """The route a request matched, as it stands where it was included, or `None`.

    From FastAPI 0.137, a route that came with a router which was included
    in another is left as it was declared, and what it amounts to where it
    was included is recorded beside it: its response class and its
    dependencies can be the including router's. That record has the
    route's attributes under the names the route has them.

    The record alone is what there is for a static frontend that a router
    serves: FastAPI names no route for it.
    """
    route = scope.get("route")
    extras = scope.get("fastapi")
    if isinstance(extras, Mapping):
        included = cast("Mapping[str, object]", extras).get("effective_route_context")
        if included is not None and (
            route is None or getattr(included, "original_route", None) is route
        ):
            return included
    return route


def _template(scope: Mapping[str, object]) -> str | None:
    """The matched route's path as declared, with the prefix of every router it is in."""
    # Since FastAPI 0.137 a router's routes stay as they were declared, and the
    # route with every include prefix applied is recorded beside it. Without
    # that, `GET /` in two routers would be one bucket.
    extras = scope.get("fastapi")
    included = (
        cast("Mapping[str, object]", extras).get("effective_route_context")
        if isinstance(extras, Mapping)
        else None
    )
    for route in (included, scope.get("route")):
        path = getattr(route, "path", None)
        if isinstance(path, str):
            return path
    return None


def _mount(scope: Mapping[str, object], template: str) -> str:
    """Where the app that owns the route is mounted, with its parameters by name.

    The server reports the path that was matched, `/t/acme`, not the path that
    was declared, `/t/{tenant}`. So the values of the mount's parameters are
    put back as names. If one cannot be found the mount is left out: a bucket
    shared too widely is better than one a caller can multiply.
    """
    root = scope.get("root_path")
    if not isinstance(root, str) or not root:
        return ""
    params = scope.get("path_params")
    if isinstance(params, Mapping):
        own = set(_PARAMETER.findall(template))
        for name, value in cast("Mapping[str, object]", params).items():
            if name in own:
                continue
            placed = rf"/{re.escape(str(value))}(?=/|$)"
            root, found = re.subn(placed, f"/{{{name}}}", root, count=1)
            if not found:
                return ""
    return root
