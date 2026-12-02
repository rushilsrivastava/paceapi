"""Asking FastAPI for the request and the response on behalf of a wrapped endpoint."""

import inspect

import pytest
from starlette.requests import Request
from starlette.responses import Response

from paceapi.integrations._hidden import REQUEST, RESPONSE, Hidden
from tests.integrations import postponed_endpoints as endpoints


def a_request() -> Request:
    return Request({"type": "http", "method": "GET", "path": "/", "headers": []})


def test_a_request_and_a_response_are_asked_for_by_keyword_after_the_endpoints_own() -> None:
    signature = Hidden(endpoints.plain).signature
    assert list(signature.parameters) == ["item_id", "user", "q", REQUEST, RESPONSE]
    asked = signature.parameters[REQUEST], signature.parameters[RESPONSE]
    assert [each.kind for each in asked] == [inspect.Parameter.KEYWORD_ONLY] * 2
    assert [each.annotation for each in asked] == [Request, Response]


def test_the_endpoints_own_annotations_are_read_where_they_were_written() -> None:
    # Under postponed annotations they are text. FastAPI before 0.117 reads them against
    # the module of whatever it was handed, which would be the wrapper's.
    signature = Hidden(endpoints.plain).signature
    assert signature.parameters["item_id"].annotation is int
    assert signature.parameters["user"].annotation == endpoints.CurrentUser
    assert signature.parameters["q"].annotation == str | None
    assert signature.parameters["q"].default is None
    assert signature.return_annotation is endpoints.Profile


def test_an_endpoint_that_asks_for_them_itself_is_asked_for_nothing_more() -> None:
    signature = Hidden(endpoints.with_both).signature
    assert list(signature.parameters) == ["request", "response", "user"]


def test_what_is_added_goes_before_whatever_takes_the_rest() -> None:
    signature = Hidden(endpoints.with_more).signature
    assert list(signature.parameters) == ["item_id", "rest", REQUEST, RESPONSE, "more"]


def test_an_annotation_that_cannot_be_read_is_left_as_it_is_and_the_others_are_read() -> None:
    # A name that exists only for the type checker. FastAPI is left to make of it what it
    # can, and must not be left to read the rest against the wrong module.
    signature = Hidden(endpoints.unreadable).signature
    assert signature.parameters["price"].annotation == "Decimal"
    assert signature.parameters["item_id"].annotation is int
    assert signature.return_annotation is endpoints.Profile
    assert list(signature.parameters) == ["item_id", "price", REQUEST, RESPONSE]


def test_a_request_asked_for_with_a_note_on_it_is_still_the_endpoints_own() -> None:
    signature = Hidden(endpoints.annotated).signature
    assert list(signature.parameters) == ["request", "item_id", RESPONSE]


def test_what_was_added_is_taken_out_of_a_call_again() -> None:
    hidden = Hidden(endpoints.plain)
    request, response = a_request(), Response()
    kwargs: dict[str, object] = {"item_id": 1, "user": None, REQUEST: request, RESPONSE: response}
    assert hidden.taken((), kwargs) == (request, response)
    assert kwargs == {"item_id": 1, "user": None}


def test_what_the_endpoint_asked_for_itself_stays_in_the_call() -> None:
    hidden = Hidden(endpoints.with_both)
    request, response = a_request(), Response()
    kwargs: dict[str, object] = {"request": request, "response": response, "user": None}
    assert hidden.taken((), kwargs) == (request, response)
    assert kwargs == {"request": request, "response": response, "user": None}


def test_a_plain_starlette_endpoint_is_handed_the_request_and_nothing_else() -> None:
    async def homepage(request: object) -> Response:
        return Response(f"hello, {request}")

    hidden = Hidden(homepage)
    request = a_request()
    kwargs: dict[str, object] = {}
    assert hidden.taken((request,), kwargs) == (request, None)
    annotated = Hidden(endpoints.with_both)
    assert annotated.taken((request,), {}) == (request, None)  # by position, as Starlette calls


def test_a_call_with_no_request_says_what_is_wrong() -> None:
    with pytest.raises(TypeError, match="plain was called without a request"):
        Hidden(endpoints.plain).taken((), {"item_id": 1})


def test_an_annotation_that_fails_in_any_way_at_all_is_left_as_it_is() -> None:
    # An annotation is code. One that names nothing is the usual failure, and not the only one.
    def endpoint(item_id: object, odd: object) -> object: ...

    endpoint.__annotations__ = {"item_id": "int", "odd": "int.nothing", "return": "str"}
    signature = Hidden(endpoint).signature
    assert signature.parameters["item_id"].annotation is int
    assert signature.parameters["odd"].annotation == "int.nothing"
    assert signature.return_annotation is str
