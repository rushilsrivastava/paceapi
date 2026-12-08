"""A key as something for FastAPI to resolve, and a key that only a request can fill.

This module needs FastAPI, as `paceapi.integrations._dependencies` does.
"""

import inspect
from collections.abc import Mapping
from typing import Annotated, cast, final, get_args, get_origin

from fastapi import Depends
from starlette.requests import HTTPConnection, Request

from paceapi._signatures import evaluated
from paceapi.keys import Key


def asked(name: str, key: Key) -> list[inspect.Parameter]:
    """A key as parameters for FastAPI to resolve and pass by name.

    The key itself is handed over as it is, so that it stays the one
    dependency an endpoint of the app may share with the limit. A key
    that only a request can fill has a check before it.
    """
    itself = _injected(name, Annotated[str | None, Depends(key)])
    wanted = _a_request_wanted_by(key)
    if wanted is None:
        return [itself]
    # FastAPI resolves them in this order, so the check speaks before the key is called.
    check = Depends(_OfARequestOnly(key, wanted))
    return [_injected(f"{name}_of_a_request", Annotated[None, check]), itself]


def checks_only(call: object) -> bool:
    """Whether a dependency is the check before a key that only a request can fill.

    It returns nothing, so what it reads of a request reaches nothing an
    endpoint makes.
    """
    return isinstance(call, _OfARequestOnly)


def _injected(name: str, annotation: object) -> inspect.Parameter:
    return inspect.Parameter(name, inspect.Parameter.KEYWORD_ONLY, annotation=annotation)


def _a_request_wanted_by(key: Key) -> str | None:
    """The parameter of a key that FastAPI fills with the request and with nothing else."""
    for parameter in evaluated(key).parameters.values():
        annotation: object = parameter.annotation
        if get_origin(annotation) is Annotated:
            annotation = get_args(annotation)[0]
        a_request = isinstance(annotation, type) and issubclass(annotation, Request)
        if a_request and parameter.default is inspect.Parameter.empty:
            return parameter.name
    return None


@final
class _OfARequestOnly:
    """Says what to change when a key that takes a `Request` is asked about a WebSocket.

    FastAPI has no request to pass such a key on a WebSocket route, and
    calls it without: "missing 1 required positional argument", which
    says nothing of the annotation that is the matter.
    """

    def __init__(self, key: Key, parameter: str) -> None:
        self._key = key
        self._parameter = parameter

    async def __call__(self, connection: HTTPConnection) -> None:
        if isinstance(connection, Request) or self._key in _replaced(connection):
            return  # a request, or a key that FastAPI calls something else in place of
        name = getattr(self._key, "__name__", type(self._key).__name__)
        msg = (
            f"The key {name} takes `{self._parameter}: Request`, and this is a WebSocket, "
            "which is not a request: FastAPI has nothing to pass it. Annotate the parameter "
            "`HTTPConnection`, from starlette.requests, which a request and a WebSocket both are."
        )
        raise TypeError(msg)


def _replaced(connection: HTTPConnection) -> Mapping[object, object]:
    """The dependencies an app has put others in place of, as a test does for a key."""
    replaced: object = getattr(connection.scope.get("app"), "dependency_overrides", None)
    return cast("Mapping[object, object]", replaced) if isinstance(replaced, Mapping) else {}
