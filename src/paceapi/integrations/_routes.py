"""Naming the route a request matched, so each route keeps its own bucket and responses."""

import re
from collections.abc import Iterable, Mapping
from typing import Final, cast

from starlette.requests import HTTPConnection
from starlette.routing import Host, Match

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


def route_kept(connection: HTTPConnection) -> str:
    """Name the route a request matched, for the responses that are kept for it.

    The name [`route_scope`][paceapi.integrations._routes.route_scope] gives,
    and two things more where that name is shared by routes that are not
    one. A bucket shared too widely only counts together what could be
    counted apart. A kept response shared too widely answers one route with
    what another made.

    - **Hosts:** Every `Host` route the request's host matches, as it was
      declared. Two sites routed by their hosts each have a `/`.
    - **Mounts:** The mount's path as it was requested, where a parameter
      of it cannot be put back by name.

    Args:
        connection: The request.

    Returns:
        The same as `route_scope` for a route that no host tells apart and
        whose mount is named, such as `"GET /v1/items/{item_id}"`. With a
        host, `"GET //a.example.org/v1/items/{item_id}"`.
    """
    scope = connection.scope
    method = scope.get("method", "WEBSOCKET")
    hosts = "".join(f"//{host}" for host in sorted(_hosts(scope)))
    template = _template(scope)
    if template is None:
        return f"{method} {hosts}{scope.get('path', '')}"
    return f"{method} {hosts}{_mount(scope, template, lost=True)}{template}"


def query_asked(connection: HTTPConnection, added: frozenset[str]) -> frozenset[str] | None:
    """The query parameters the route a request matched declares, or `None` for any of them.

    A route of FastAPI's hands its endpoint and its dependencies the
    parameters they declare, and those are the ones. Any other route, and
    a request that has matched none yet, as in a middleware on its way
    in, declares none: the whole query tells its responses apart.

    What the wrapper of the endpoint added to what the endpoint takes,
    `added`, is not the endpoint's to declare.
    """
    route = matched(connection.scope)
    dependant: object = getattr(route, "dependant", None)
    if dependant is None:
        return None
    from paceapi.integrations._query import query_read  # noqa: PLC0415 - needs FastAPI

    provider: object = getattr(route, "dependency_overrides_provider", None)
    return query_read(dependant, provider, added)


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


def _hosts(scope: Mapping[str, object]) -> list[str]:
    """The hosts, as declared, of every `Host` route that the request's host matches.

    Starlette records the router a request came in by, and not the routes
    it took from there. So every `Host` route under that router is asked,
    whichever the request went through: a request's host matches the same
    ones each time, and that is all a name has to do. The host as it was
    declared is used, never the header: a caller cannot make new names.

    A route is under the router if it is among its routes, or among the
    `routes` of one that is. One inside an app that shows no `routes`, as
    an ASGI wrapper of an app's own shows none, is not found.
    """
    found: list[str] = []
    seen: set[int] = set()
    left: list[object] = [getattr(scope.get("router"), "routes", None)]
    while left:
        routes = left.pop()
        if not isinstance(routes, Iterable):
            continue
        for route in cast("Iterable[object]", routes):
            if id(route) in seen:
                continue  # an app that is mounted in itself comes round again
            seen.add(id(route))
            if isinstance(route, Host) and route.matches(dict(scope))[0] is not Match.NONE:
                found.append(route.host)
            within: object = getattr(route, "routes", None)
            if within:
                left.append(within)
    return found


def _mount(scope: Mapping[str, object], template: str, *, lost: bool = False) -> str:
    """Where the app that owns the route is mounted, with its parameters by name.

    The server reports the path that was matched, `/t/acme`, not the path that
    was declared, `/t/{tenant}`. So the values of the mount's parameters are
    put back as names. If one cannot be found the mount is left out: a bucket
    shared too widely is better than one a caller can multiply. With `lost`,
    it is given as it was matched instead, for what must not be shared.
    """
    root = scope.get("root_path")
    if not isinstance(root, str) or not root:
        return ""
    matched_as = root
    params = scope.get("path_params")
    if isinstance(params, Mapping):
        own = set(_PARAMETER.findall(template))
        for name, value in cast("Mapping[str, object]", params).items():
            if name in own:
                continue
            placed = rf"/{re.escape(str(value))}(?=/|$)"
            root, found = re.subn(placed, f"/{{{name}}}", root, count=1)
            if not found:
                return matched_as if lost else ""
    return root
