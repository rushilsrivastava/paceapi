"""A value a FastAPI endpoint returns is kept as the response FastAPI makes of it."""

import asyncio
import dataclasses
import datetime as dt
import threading
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any, Self

import pytest
from fastapi import APIRouter, Depends, FastAPI, Response
from fastapi.exceptions import ResponseValidationError
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field, model_validator
from starlette.requests import Request

from paceapi.integrations._hidden import REQUEST, RESPONSE
from tests.integrations.responses import MADE, STORED, Answered, Kept

type Decorator = Callable[[Callable[..., object]], Callable[..., object]]
"""What goes between a route and its endpoint: the cache's decorator, or nothing."""

HIT = "paceapi; hit"
THEN = dt.datetime(2026, 12, 3, tzinfo=dt.UTC)


class Model(BaseModel):
    id: int
    display_name: str = Field(alias="displayName")
    internal: str = Field(default="", exclude=True)
    note: str | None = None
    ratio: float = 1e16
    when: dt.datetime = THEN


class Wide(Model):
    password: str = "hunter2"  # noqa: S105 - what a wider model holds and the route's does not


@dataclasses.dataclass
class Point:
    x: int


def routes(app: FastAPI, cached: Callable[[str], Decorator], calls: Counter[str]) -> None:  # noqa: C901 - one route for each way FastAPI makes a response
    """Put on an app one route for each way FastAPI makes a response of a returned value."""
    router = APIRouter(default_response_class=PlainTextResponse)
    inner = FastAPI()

    @app.get("/any", response_model=Model)
    @cached("any")
    async def any_() -> Any:  # noqa: ANN401 - as an adopter's endpoints are annotated
        calls["/any"] += 1
        return Model(id=1, displayName="Ada é")

    @app.get("/excluded", response_model=Model)
    @cached("excluded")
    async def excluded() -> Any:  # noqa: ANN401 - as above
        calls["/excluded"] += 1
        return Model(id=1, displayName="Ada", internal="not for the wire")

    @app.get(
        "/wider",
        response_model=Model,
        response_model_exclude={"ratio"},
        response_model_exclude_none=True,
    )
    @cached("wider")
    async def wider() -> Any:  # noqa: ANN401 - as above
        calls["/wider"] += 1
        return Wide(id=1, displayName="Ada")

    @app.get("/unset", response_model=Model, response_model_exclude_unset=True)
    @cached("unset")
    async def unset() -> Any:  # noqa: ANN401 - as above
        calls["/unset"] += 1
        return Model(id=1, displayName="Ada")

    @app.get("/by-name", response_model=Model, response_model_by_alias=False)
    @cached("by-name")
    def by_name() -> Any:  # noqa: ANN401 - as above
        calls["/by-name"] += 1
        return {"id": 3, "displayName": "not async, and from a dictionary"}

    @app.get("/created", response_model=Model, status_code=201)
    @cached("created")
    async def created(response: Response) -> Any:  # noqa: ANN401 - as above
        calls["/created"] += 1
        response.headers["X-Made-By"] = "the endpoint"
        return Model(id=4, displayName="Created")

    @app.get("/accepted", response_model=Model)
    @cached("accepted")
    async def accepted(response: Response) -> Any:  # noqa: ANN401 - as above
        calls["/accepted"] += 1
        response.status_code = 202
        return Model(id=5, displayName="Accepted")

    @app.get("/no-model", response_model=None)
    @cached("no-model")
    async def no_model() -> dict[str, object]:
        calls["/no-model"] += 1
        return {"when": dt.date(2026, 12, 3), "items": [1, 2.5, None]}

    @app.get("/listed")
    @cached("listed")
    async def listed() -> list[Model]:
        calls["/listed"] += 1
        return [Model(id=6, displayName="Listed")]

    @app.get("/point")
    @cached("point")
    async def point() -> Point:
        calls["/point"] += 1
        return Point(x=7)

    @app.get("/text", response_class=PlainTextResponse)
    @cached("text")
    async def text() -> str:
        calls["/text"] += 1
        return "plain text, as the route says"

    @router.get("/routed")
    @cached("routed")
    async def routed() -> str:
        calls["/v1/routed"] += 1
        return "plain text, as the router says"

    @inner.get("/mounted", response_model=Model)
    @cached("mounted")
    async def mounted() -> Any:  # noqa: ANN401 - as above
        calls["/inner/mounted"] += 1
        return Model(id=8, displayName="Mounted")

    @app.get("/empty", status_code=204, response_model=None)
    @cached("empty")
    async def empty() -> None:
        calls["/empty"] += 1

    app.include_router(router, prefix="/v1")
    app.mount("/inner", inner)


PATHS = (
    "/any",
    "/excluded",
    "/wider",
    "/unset",
    "/by-name",
    "/created",
    "/accepted",
    "/no-model",
    "/listed",
    "/point",
    "/text",
    "/v1/routed",
    "/inner/mounted",
    "/empty",
)


def shown(response: Any) -> tuple[int, bytes, list[tuple[str, str]]]:  # noqa: ANN401 - either client's
    """What a client is sent, apart from what the cache says of it and of how it came by it."""
    ours = ("etag", "cache-status", "cache-control")
    headers = sorted((name, value) for name, value in response.headers.items() if name not in ours)
    return response.status_code, response.content, headers


def as_it_is(_: str) -> Decorator:
    return lambda endpoint: endpoint


@pytest.mark.parametrize("path", PATHS)
def test_a_returned_value_is_sent_as_fastapi_sends_it_and_kept_so(path: str) -> None:
    kept, bare, cached = Kept(), FastAPI(), FastAPI()
    calls: Counter[str] = Counter()
    routes(bare, as_it_is, Counter())
    # Shared, so that nothing is added to what FastAPI sends but the tag, the status and
    # how long the response may be kept.
    routes(cached, lambda name: kept.pages.response(name, shared=True), calls)

    with TestClient(bare) as theirs, TestClient(cached) as ours:
        expected = shown(theirs.get(path))
        made, again = ours.get(path), ours.get(path)
    assert shown(made) == expected
    assert shown(again) == expected
    assert made.headers["cache-status"] == STORED
    assert again.headers["cache-status"].startswith(HIT)
    assert made.headers["cache-control"] == again.headers["cache-control"] == "max-age=60"
    # Strong: these very bytes are sent each time.
    assert made.headers["etag"] == again.headers["etag"]
    assert made.headers["etag"].startswith('"')
    assert calls[path] == 1
    assert kept.watching.errors == []


def test_what_fastapi_leaves_out_of_a_response_is_never_kept() -> None:
    kept, app = Kept(), FastAPI()
    routes(app, lambda name: kept.pages.response(name, shared=True), Counter())

    with TestClient(app) as client:
        for path in ("/excluded", "/wider"):
            for _ in range(2):
                body = client.get(path).text
                assert "not for the wire" not in body
                assert "hunter2" not in body
                assert '"displayName":"Ada"' in body


def test_a_hit_is_sent_with_what_this_request_put_on_its_response() -> None:
    kept, app = Kept(), FastAPI()
    requests = iter(range(1, 10))

    def numbered(response: Response) -> None:
        # As a rate limit's headers are: about this request, and no other.
        response.headers["X-Request"] = str(next(requests))

    @app.get("/it", response_model=Model, dependencies=[Depends(numbered)])
    @kept.pages.response("it", shared=True)
    async def it(response: Response) -> Any:  # noqa: ANN401 - as an adopter's endpoints are annotated
        response.headers["X-Made"] = str(kept.called())
        return Model(id=1, displayName="Ada")

    with TestClient(app) as client:
        made, again = client.get("/it"), client.get("/it")
    assert (made.headers["x-request"], made.headers["x-made"]) == ("1", "1")
    assert (again.headers["x-request"], again.headers["x-made"]) == ("2", "1")
    assert again.headers["cache-status"].startswith(HIT)
    assert made.content == again.content


def test_a_header_the_endpoint_replaced_is_sent_once_and_is_the_endpoints() -> None:
    kept, app = Kept(), FastAPI()
    requests = iter(range(1, 10))

    def defaults(response: Response) -> None:
        response.headers["Cache-Control"] = "max-age=0"
        response.headers["X-Tier"] = "default"
        response.headers["X-Request"] = str(next(requests))

    @app.get("/it", dependencies=[Depends(defaults)])
    @kept.pages.response("it", shared=True)
    async def it(response: Response) -> dict[str, int]:
        response.headers["Cache-Control"] = "max-age=300"
        response.headers["X-Tier"] = "gold"
        return {"made": kept.called()}

    with TestClient(app) as client:
        made, again = client.get("/it"), client.get("/it")
    assert again.headers["cache-status"].startswith(HIT)
    for got in (made, again):  # the hit is sent as the miss was, and not with both
        assert got.headers.get_list("x-tier") == ["gold"]
        assert got.headers.get_list("cache-control") == ["max-age=300"]
    assert (made.headers["x-request"], again.headers["x-request"]) == ("1", "2")


def test_what_a_dependency_said_and_the_endpoint_took_back_keeps_no_response_out() -> None:
    kept, app = Kept(), FastAPI()

    def careful(response: Response) -> None:
        response.headers["Cache-Control"] = "no-store"  # unless the endpoint says otherwise

    @app.get("/it", dependencies=[Depends(careful)])
    @kept.pages.response("it", shared=True)
    async def it(response: Response) -> dict[str, int]:
        response.headers["Cache-Control"] = "max-age=300"
        return {"made": kept.called()}

    @app.get("/left", dependencies=[Depends(careful)])
    @kept.pages.response("left", shared=True)
    async def left() -> dict[str, int]:
        return {"made": kept.called()}

    with TestClient(app) as client:
        made, again = client.get("/it"), client.get("/it")
        assert (made.headers["cache-status"], again.json()) == (STORED, {"made": 1})
        assert again.headers["cache-status"].startswith(HIT)
        assert again.headers.get_list("cache-control") == ["max-age=300"]
        # Left to stand, what the dependency said is heeded: it is about the whole response.
        assert [client.get("/left").headers["cache-status"] for _ in range(2)] == [MADE] * 2


def test_a_hit_validates_and_serializes_nothing() -> None:
    kept, app = Kept(), FastAPI()
    validated: list[int] = []

    class Counted(BaseModel):
        id: int

        @model_validator(mode="after")
        def count(self) -> Self:
            validated.append(self.id)
            return self

    @app.get("/it", response_model=Counted)
    @kept.pages.response("it", shared=True)
    async def it() -> Any:  # noqa: ANN401 - as an adopter's endpoints are annotated
        return {"id": kept.called()}

    with TestClient(app) as client:
        assert [client.get("/it").json() for _ in range(3)] == [{"id": 1}] * 3
    assert validated == [1]


def test_one_endpoint_on_two_routes_is_made_a_response_of_by_each() -> None:
    kept, app = Kept(), FastAPI()

    class Short(BaseModel):
        id: int

    class Long(Short):
        bio: str

    @app.get("/short", response_model=Short)
    @app.get("/long", response_model=Long)
    @kept.pages.response("both", shared=True)
    async def both() -> Any:  # noqa: ANN401 - as an adopter's endpoints are annotated
        kept.called()
        return Long(id=1, bio="mathematician")

    with TestClient(app) as client:
        for _ in range(2):
            assert client.get("/short").json() == {"id": 1}
            assert client.get("/long").json() == {"id": 1, "bio": "mathematician"}
    assert kept.calls == 2


def test_what_the_routes_model_refuses_is_fastapis_error_and_is_not_kept() -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/wrong", response_model=Model)
    @kept.pages.response("wrong", shared=True)
    async def wrong() -> Any:  # noqa: ANN401 - as an adopter's endpoints are annotated
        return {"id": f"not a number, {kept.called()}"}

    with TestClient(app) as client:
        for _ in range(2):
            with pytest.raises(ResponseValidationError):
                client.get("/wrong")
    assert kept.calls == 2
    assert kept.watching.errors == []


def test_what_an_endpoint_that_is_not_async_returns_is_validated_in_a_thread() -> None:
    kept, app = Kept(), FastAPI()
    threads: dict[str, int] = {}

    class Checked(BaseModel):
        id: int

        @model_validator(mode="after")
        def note(self) -> Self:
            threads["validated"] = threading.get_ident()
            return self

    async def on_the_loop() -> None:
        threads["loop"] = threading.get_ident()

    @app.get("/it", response_model=Checked, dependencies=[Depends(on_the_loop)])
    @kept.pages.response("it", shared=True)
    def it() -> Any:  # noqa: ANN401 - as an adopter's endpoints are annotated
        # Validating can be slow, or read a database: FastAPI keeps it off the loop.
        return {"id": 1}

    with TestClient(app) as client:
        assert client.get("/it").json() == {"id": 1}
    assert threads["validated"] != threads["loop"]


def headers_of_the_body(response: Answered) -> list[str]:
    return [name for name in response.headers if name.startswith("content-")]


def test_a_request_that_has_the_response_already_is_told_so() -> None:
    kept, app = Kept(), FastAPI()
    requests = iter(range(1, 10))

    def numbered(response: Response) -> None:
        response.headers["X-Request"] = str(next(requests))

    @app.get("/it", response_model=Model, dependencies=[Depends(numbered)])
    @kept.pages.response("it", shared=True)
    async def it() -> Any:  # noqa: ANN401 - as an adopter's endpoints are annotated
        kept.called()
        return Model(id=1, displayName="Ada")

    with TestClient(app) as client:
        tag = client.get("/it").headers["etag"]
        from_kept = client.get("/it", headers={"If-None-Match": tag})
        made_again = client.get("/it", headers={"If-None-Match": tag, "Cache-Control": "no-cache"})
    for number, got in (("2", from_kept), ("3", made_again)):
        assert (got.status_code, got.content) == (304, b"")
        assert got.headers["etag"] == tag
        assert got.headers["x-request"] == number
        assert headers_of_the_body(got) == []
    assert kept.calls == 2


def test_a_response_class_that_holds_no_body_is_sent_and_not_kept(tmp_path: Path) -> None:
    kept, app = Kept(), FastAPI()
    report = tmp_path / "report.csv"
    report.write_text("day,total\n")

    @app.get("/report", response_class=FileResponse)
    @kept.pages.response("report", shared=True)
    async def download() -> str:
        kept.called()
        return str(report)

    with TestClient(app) as client:
        for _ in range(2):
            got = client.get("/report")
            assert got.text == "day,total\n"
            assert got.headers["cache-status"] == MADE
    assert kept.calls == 2


def test_a_value_with_no_route_to_say_what_is_made_of_it_is_passed_on() -> None:
    kept = Kept()

    @kept.pages.response("it", shared=True)
    async def it() -> dict[str, int]:
        return {"made": kept.called()}

    # Called with a response to put headers on, as FastAPI calls it, and with a request
    # that matched no route of FastAPI's: nothing says what response to make of the value.
    request = Request(
        {"type": "http", "method": "GET", "path": "/", "query_string": b"", "headers": []}
    )
    wrapper: Callable[..., Any] = it
    out = Response()
    got = [asyncio.run(wrapper(**{REQUEST: request, RESPONSE: out})) for _ in range(2)]
    assert got == [{"made": 1}, {"made": 2}]
    assert out.headers["cache-status"] == f"{MADE}, {MADE}"
