"""Asking for the request and the response on behalf of an endpoint that is wrapped."""

import inspect
from collections.abc import Callable, Sequence
from typing import Annotated, Final, cast, final, get_args, get_origin

from starlette.requests import Request
from starlette.responses import Response

from paceapi._signatures import evaluated

REQUEST: Final = "_pace_request"
"""The parameter a wrapped endpoint is handed the request in, if it asks for none itself."""

RESPONSE: Final = "_pace_response"
"""The parameter it is handed the response in, to put headers on."""


@final
class Hidden:
    """What the wrapper of an endpoint says it takes, and how it finds the request in a call.

    FastAPI fills in a parameter annotated `Request` or `Response`, and
    reads `__signature__` to learn what an endpoint takes. So the wrapper
    of an endpoint that asks for neither says it takes two parameters
    more, by keyword only and under names no endpoint uses, and takes them
    out of the call again before the endpoint sees it. They never reach
    the OpenAPI document.

    What else the wrapper is to say it takes, `also`, is added the same
    way. Whoever asked for it takes it out of the call.

    The endpoint's own annotations are evaluated here, where they were
    written. FastAPI before 0.117 reads text annotations against the
    module of the function it is handed, which is the wrapper's.

    Attributes:
        signature: What the wrapper says it takes.
        added: The names of the parameters it takes that the endpoint
            does not.
    """

    def __init__(
        self, endpoint: Callable[..., object], also: Sequence[inspect.Parameter] = ()
    ) -> None:
        own = evaluated(endpoint)
        parameters = list(own.parameters.values())
        self._name: str = getattr(endpoint, "__name__", type(endpoint).__name__)
        self._request = _asked_for(parameters, Request)
        self._response = _asked_for(parameters, Response)
        added = [
            inspect.Parameter(name, inspect.Parameter.KEYWORD_ONLY, annotation=kind)
            for name, kind, asked in (
                (REQUEST, Request, self._request),
                (RESPONSE, Response, self._response),
            )
            if asked is None
        ]
        rest = [each for each in parameters if each.kind is inspect.Parameter.VAR_KEYWORD]
        first = [each for each in parameters if each.kind is not inspect.Parameter.VAR_KEYWORD]
        self.signature: inspect.Signature = own.replace(parameters=[*first, *added, *also, *rest])
        self.added: frozenset[str] = frozenset(each.name for each in (*added, *also))

    def taken(
        self, args: Sequence[object], kwargs: dict[str, object]
    ) -> tuple[Request, Response | None]:
        """Find the request and the response of a call, and take out what was added to it.

        Args:
            args: The call's positional arguments.
            kwargs: Its keyword arguments. What the endpoint did not ask
                for is removed.

        Returns:
            The request; and the response FastAPI made for headers to be
            put on, or `None` when the endpoint was not called by FastAPI.

        Raises:
            TypeError: If the call has no request.
        """
        request = kwargs.pop(REQUEST, None) if self._request is None else kwargs.get(self._request)
        if not isinstance(request, Request):
            # A plain Starlette endpoint is handed the request and nothing else.
            request = _a_request((*args, *kwargs.values()))
        if request is None:
            msg = (
                f"{self._name} was called without a request, so there is nothing to tell a "
                "kept response by. This decorator is for endpoints, which are called with one."
            )
            raise TypeError(msg)
        if self._response is None:
            response = kwargs.pop(RESPONSE, None)
        else:
            response = kwargs.get(self._response)
        return cast("Request", request), response if isinstance(response, Response) else None


def _a_request(given: Sequence[object]) -> object:
    """The first request among a call's arguments, or `None`."""
    for each in given:
        if isinstance(each, Request):
            return cast("object", each)
    return None


def _asked_for(parameters: Sequence[inspect.Parameter], kind: type[object]) -> str | None:
    """The name of the parameter an endpoint asks for a request, or a response, in."""
    for parameter in parameters:
        annotation: object = parameter.annotation
        if get_origin(annotation) is Annotated:
            annotation = get_args(annotation)[0]
        if isinstance(annotation, type) and issubclass(annotation, kind):
            return parameter.name
    return None
