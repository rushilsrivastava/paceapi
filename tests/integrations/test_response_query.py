"""What of a request's query tells one kept response from another: what the route declares."""

import functools
from collections.abc import AsyncIterator, Callable
from types import SimpleNamespace
from typing import Annotated, cast

import pydantic
import pytest
from fastapi import Depends, FastAPI, Header, Query, Request, Response, Security
from fastapi.security import APIKeyQuery, HTTPBearer
from fastapi.security.base import SecurityBase
from fastapi.testclient import TestClient
from pydantic import (
    AliasChoices,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    GetCoreSchemaHandler,
    PydanticDeprecatedSince20,
    RootModel,
    model_validator,
)
from pydantic_core import CoreSchema, core_schema
from starlette.applications import Starlette
from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse
from starlette.routing import Route

from paceapi import Limiter
from paceapi.integrations._query import query_read
from paceapi.keys import client_ip, first_of
from tests.integrations.responses import STORED, Kept

HIT = "paceapi; hit"


def paging(page: int = 1, per: Annotated[int, Query(alias="perPage")] = 10) -> tuple[int, int]:
    return page, per


Paging = Annotated[tuple[int, int], Depends(paging)]


def kept_for(client: TestClient, *asked: str) -> list[bool]:
    """Whether each of some requests, in turn, was answered with what was kept already."""
    return [client.get(path).headers["cache-status"].startswith(HIT) for path in asked]


def test_a_parameter_the_route_does_not_declare_makes_no_new_response() -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/products")
    @kept.pages.response()
    async def products(page: int = 1) -> dict[str, int]:
        return {"page": page, "made": kept.called()}

    with TestClient(app) as client:
        first = client.get("/products")
        assert first.headers["cache-status"] == STORED
        for junk in ("?utm_source=a", "?utm_source=b&x=1", "?x=2"):
            again = client.get(f"/products{junk}")
            assert again.headers["cache-status"].startswith(HIT)
            assert again.json() == first.json()
        second = client.get("/products?page=2&utm_source=a")
        assert (second.json()["page"], second.headers["cache-status"]) == (2, STORED)
        assert client.get("/products?x=1&page=2").json() == second.json()
    assert kept.calls == 2


def test_what_a_dependency_declares_is_read_as_what_the_endpoint_declares_is() -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/items")
    @kept.pages.response()
    async def items(paged: Paging, sort: str = "name") -> list[object]:
        return [*paged, sort, kept.called()]

    with TestClient(app) as client:
        assert kept_for(client, "/items", "/items?perPage=5", "/items?sort=price") == [False] * 3
        assert kept_for(client, "/items?per=5", "/items?perPage=5&ref=mail") == [True, True]
        assert client.get("/items?perPage=5").json()[:3] == [1, 5, "name"]
    assert kept.calls == 3


def test_a_parameter_given_more_than_once_is_told_by_every_value_in_order() -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/tagged")
    @kept.pages.response()
    async def tagged(tag: Annotated[list[str], Query()]) -> list[str]:
        return tag

    with TestClient(app) as client:
        asked = ("/tagged?tag=a&tag=b", "/tagged?tag=b&tag=a", "/tagged?tag=a&x=1&tag=b")
        assert kept_for(client, *asked) == [False, False, True]


def pool(request: Request) -> str:
    """What an app keeps for its dependencies, reached through the request."""
    return str(request.app.state.pool)


def pool_of(connection: HTTPConnection) -> str:
    return str(connection.app.state.pool)


def test_an_endpoint_that_takes_the_request_is_told_by_what_it_declares() -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/orders")
    @kept.pages.response()
    async def orders(request: Request, page: int = 1) -> list[object]:
        return [page, request.url.path, kept.called()]

    with TestClient(app) as client:
        asked = ("/orders?page=1", "/orders?page=1&utm_source=mail", "/orders?page=2")
        assert kept_for(client, *asked) == [False, True, False]


@pytest.mark.parametrize("held", [pool, pool_of])
def test_a_dependency_that_takes_the_request_is_told_by_what_it_declares(
    held: Callable[..., str],
) -> None:
    kept, app = Kept(), FastAPI()
    app.state.pool = "pool"

    @app.get("/orders")
    @kept.pages.response()
    async def orders(db: Annotated[str, Depends(held)], page: int = 1) -> list[object]:
        return [page, db, kept.called()]

    with TestClient(app) as client:
        asked = ("/orders?page=1", "/orders?page=1&utm_source=mail", "/orders?page=2")
        assert kept_for(client, *asked) == [False, True, False]


def test_a_dependency_listed_on_a_route_that_keeps_the_request_changes_no_key() -> None:
    kept, app = Kept(), FastAPI()
    seen: list[Request] = []

    async def paged(req: Request, res: Response, paging: Paging) -> AsyncIterator[tuple[int, int]]:
        """As a library that pages a route's results keeps the request, for whoever pages."""
        seen.append(req)
        yield paging

    @app.get("/orders", dependencies=[Depends(paged)])
    @kept.pages.response()
    async def orders() -> int:
        return kept.called()

    with TestClient(app) as client:
        asked = ("/orders?page=1", "/orders?page=1&utm=1", "/orders?page=2", "/orders?perPage=5")
        assert kept_for(client, *asked) == [False, True, False, False]
    assert len(seen) == len(asked)


def whole_query(request: Request) -> str:
    return request.url.query


def test_a_parameter_read_off_the_request_is_in_no_key_until_it_is_declared_or_named() -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/undeclared")
    @kept.pages.response()
    async def undeclared(request: Request) -> str | None:
        return request.query_params.get("sort")

    @app.get("/declared")
    @kept.pages.response()
    async def declared(request: Request, sort: str | None = None) -> list[str | None]:
        return [sort, request.query_params.get("sort")]

    @app.get("/named")
    @kept.pages.response(key=whole_query)
    async def named(request: Request) -> str | None:
        return request.query_params.get("sort")

    with TestClient(app) as client:
        # Nothing says that `sort` is read, so its two values are one response.
        assert [client.get(f"/undeclared?sort={by}").json() for by in "ab"] == ["a", "a"]
        assert [client.get(f"/declared?sort={by}").json() for by in "ab"] == [["a"] * 2, ["b"] * 2]
        assert [client.get(f"/named?sort={by}").json() for by in "ab"] == ["a", "b"]


def test_fastapis_own_security_schemes_read_what_they_say_they_read() -> None:
    kept, app = Kept(), FastAPI()
    key, bearer = APIKeyQuery(name="api_key", auto_error=False), HTTPBearer(auto_error=False)

    @app.get("/keyed")
    @kept.pages.response()
    async def keyed(given: Annotated[str | None, Security(key)]) -> str | None:
        return given

    @app.get("/open", dependencies=[Depends(bearer)])
    @kept.pages.response()
    async def opened() -> int:
        return kept.called()

    with TestClient(app) as client:
        assert client.get("/keyed?api_key=one").json() == "one"
        assert client.get("/keyed?api_key=two").json() == "two"  # the key is in the query
        assert kept_for(client, "/keyed?api_key=one&utm=1") == [True]
        # A scheme of FastAPI's takes the request to read a header, and no more of it.
        assert kept_for(client, "/open", "/open?utm=1") == [False, True]


class OwnBearer(HTTPBearer):
    """A scheme of an app's own, made from one of FastAPI's as apps make them."""


class OwnKey(APIKeyQuery):
    """A key in the query, read by a class of an app's own."""


class Declaring(SecurityBase):
    """A scheme of an app's own that declares the parameter it reads."""

    def __init__(self) -> None:
        self.model = HTTPBearer().model
        self.scheme_name = "declaring"

    async def __call__(self, token: Annotated[str | None, Query()] = None) -> str | None:
        return token


def test_a_scheme_of_an_apps_own_reads_what_it_says_and_what_it_declares() -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/own", dependencies=[Depends(OwnBearer(auto_error=False))])
    @kept.pages.response()
    async def own() -> int:
        return kept.called()

    @app.get("/keyed")
    @kept.pages.response()
    async def keyed(
        given: Annotated[str | None, Security(OwnKey(name="api_key", auto_error=False))],
    ) -> str | None:
        return given

    @app.get("/declaring")
    @kept.pages.response(shared=True)
    async def declaring(token: Annotated[str | None, Security(Declaring())]) -> str | None:
        return token

    with TestClient(app) as client:
        assert kept_for(client, "/own", "/own?utm=1") == [False, True]
        for path, name in (("/keyed", "api_key"), ("/declaring", "token")):
            assert [client.get(f"{path}?{name}={of}").json() for of in "ab"] == ["a", "b"]
            assert kept_for(client, f"{path}?{name}=a&utm=1") == [True]


def test_a_scheme_is_read_through_what_wraps_it() -> None:
    kept, app = Kept(), FastAPI()
    key = APIKeyQuery(name="api_key", auto_error=False)

    @functools.wraps(key)
    async def traced(request: Request) -> str | None:
        return await key(request)

    @functools.wraps(functools.partial(traced))
    async def twice(request: Request) -> str | None:
        return await key(request)

    @app.get("/traced")
    @kept.pages.response()
    async def traced_page(given: Annotated[str | None, Security(traced)]) -> str | None:
        return given

    @app.get("/twice")
    @kept.pages.response()
    async def twice_page(given: Annotated[str | None, Security(twice)]) -> str | None:
        return given

    with TestClient(app) as client:
        assert [client.get(f"/traced?api_key={of}").json() for of in "ab"] == ["a", "b"]
        assert kept_for(client, "/traced?api_key=a&utm=1") == [True]
        # However many times over, and in whichever order.
        assert [client.get(f"/twice?api_key={of}").json() for of in "ab"] == ["a", "b"]
    # FastAPI finds a scheme through a partial as well, where it can call one.
    partly = recorded(call=functools.partial(functools.partial(key)))
    assert query_read(partly, None, frozenset()) == frozenset({"q", "api_key"})


def by_header(request: Request, x_user: Annotated[str | None, Header()] = None) -> str | None:
    """Who a request is from, worked out by FastAPI: it takes the request as well."""
    return x_user if request.method == "GET" else None


def by_tenant(tenant: Annotated[str | None, Query()] = None) -> str | None:
    return tenant


def test_what_only_a_caller_key_or_a_listed_limit_declares_is_in_no_key() -> None:
    kept, app, limiter = Kept(caller=by_api_key), FastAPI(), Limiter()
    limit = limiter.limit("100/minute", key=first_of(by_tenant, client_ip))

    @app.get("/limited", dependencies=[Depends(limit)])
    @kept.pages.response(shared=True)
    async def limited() -> int:
        return kept.called()

    @app.get("/apart")
    @kept.pages.response()
    async def apart() -> int:
        return kept.called()

    with TestClient(app) as client:
        # Neither changes what the endpoint makes: a route that is shared keeps one response.
        asked = ("/limited", "/limited?api_key=ada", "/limited?tenant=acme", "/limited?utm=1")
        assert kept_for(client, *asked) == [False, True, True, True]
        # Who the caller is tells responses apart by itself, where they are kept apart.
        apart_ones = ("/apart?api_key=ada", "/apart?api_key=grace", "/apart?api_key=ada&utm=1")
        assert kept_for(client, *apart_ones) == [False, False, True]


def by_api_key(api_key: Annotated[str | None, Query()] = None) -> str | None:
    return api_key


def test_a_key_of_paceapis_that_the_endpoint_is_handed_is_read_as_any_dependency_is() -> None:
    kept, app, limiter = Kept(), FastAPI(), Limiter()
    caller = first_of(by_api_key, client_ip)  # the key the app also limits by

    @app.get("/whoami", dependencies=[Depends(limiter.limit("100/minute", key=caller))])
    @kept.pages.response()
    async def whoami(who: Annotated[str | None, Depends(caller)]) -> str | None:
        return who

    def greeted(who: Annotated[str | None, Depends(caller)]) -> str:
        return f"hello {who}"

    @app.get("/hello")
    @kept.pages.response()
    async def hello(greeting: Annotated[str, Depends(greeted)]) -> str:
        return greeting

    with TestClient(app) as client:
        # What the endpoint is handed reaches what it makes: the limit's own key does not.
        assert client.get("/whoami?api_key=ada").json() == "ada"
        assert client.get("/whoami?api_key=grace").json() == "grace"
        assert client.get("/hello?api_key=ada").json() == "hello ada"
        assert client.get("/hello?api_key=grace").json() == "hello grace"


def test_a_dependency_of_a_class_that_names_no_module_is_read_as_any_other_is() -> None:
    kept, app = Kept(), FastAPI()

    class Unplaced:
        """A dependency of a class that names no module, as one made by `exec` may be."""

        def __call__(self, n: int = 0) -> int:
            return n

    Unplaced.__module__ = cast("str", None)

    @app.get("/unplaced", dependencies=[Depends(Unplaced())])
    @kept.pages.response()
    async def unplaced() -> int:
        return kept.called()

    with TestClient(app) as client:
        asked = ("/unplaced?n=1", "/unplaced?n=2", "/unplaced?n=1&utm=1")
        assert kept_for(client, *asked) == [False, False, True]


def recorded(*, without: str = "", **changed: object) -> SimpleNamespace:
    """What FastAPI records of an endpoint that declares `q`, with some of it changed."""
    told = SimpleNamespace(annotation=str, validation_alias=None)
    whole: dict[str, object] = {
        "call": by_api_key,
        "name": None,
        "query_params": [SimpleNamespace(alias="q", field_info=told)],
        "dependencies": [],
    }
    whole.update(changed)
    whole.pop(without, None)
    return SimpleNamespace(**whole)


@pytest.mark.parametrize(
    "record",
    [
        *(
            recorded(without=name)
            for name in (
                "call",
                "name",
                "query_params",
                "dependencies",
            )
        ),
        # A parameter with no name a request gives it, and one whose type is not recorded,
        # as Pydantic 1 does not record it.
        recorded(query_params=[SimpleNamespace(field_info=SimpleNamespace(annotation=str))]),
        recorded(query_params=[SimpleNamespace(alias="q", field_info=SimpleNamespace())]),
        recorded(query_params=[SimpleNamespace(alias="q")]),
        recorded(dependencies=[recorded(without="query_params")]),
    ],
)
def test_a_route_that_is_not_recorded_as_expected_is_told_by_the_whole_query(
    record: SimpleNamespace,
) -> None:
    assert query_read(recorded(), None, frozenset()) == frozenset({"q"})
    assert query_read(record, None, frozenset()) is None


class Filters(BaseModel):
    q: str | None = None
    sort_by: str = "name"


def filtered(filters: Annotated[Filters, Query()]) -> Filters:
    return filters


def test_a_model_of_query_parameters_is_told_by_what_its_fields_name() -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/search")
    @kept.pages.response()
    async def search(filters: Annotated[Filters, Query()]) -> str | None:
        return filters.q

    @app.get("/under")
    @kept.pages.response()
    async def under(filters: Annotated[Filters, Depends(filtered)], page: int = 1) -> str:
        return f"{filters.q} on {page}"

    with TestClient(app) as client:
        asked = ("/search?q=a", "/search?q=a&utm=1", "/search?q=b", "/search?utm=1&q=b")
        assert kept_for(client, *asked) == [False, True, False, True]
        assert client.get("/search?q=a&utm=2").json() == "a"
        # A model of a dependency's, beside a parameter of the endpoint's.
        asked = ("/under?q=a", "/under?q=a&utm=1", "/under?q=a&page=2", "/under?q=b&page=2")
        assert kept_for(client, *asked) == [False, True, False, False]


class Titled(BaseModel):
    model_config = ConfigDict(alias_generator=str.title)

    per_page: int = 10
    cursor: Annotated[str | None, Field(validation_alias="after")] = None


def a_model(model: object, *beside: object) -> SimpleNamespace:
    """What FastAPI records of an endpoint whose query parameters are a model's.

    Args:
        model: The parameter's type.
        *beside: What is written beside `Query()` in the parameter's `Annotated`.
    """
    told = SimpleNamespace(annotation=model, validation_alias=None, metadata=list(beside))
    return recorded(query_params=[SimpleNamespace(alias="filters", field_info=told)])


def test_a_field_of_a_model_is_read_under_its_name_and_under_what_it_is_also_called() -> None:
    # Which of them a request may use is for the model and for the FastAPI that reads it.
    read = query_read(a_model(Filters), None, frozenset())
    assert read == frozenset({"filters", "q", "sort_by"})
    read = query_read(a_model(Titled), None, frozenset())
    assert read == frozenset({"filters", "per_page", "Per_Page", "cursor", "Cursor", "after"})


class Open(BaseModel):
    model_config = ConfigDict(extra="allow")

    q: str | None = None


class Shut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    q: str | None = None


class Renamed(BaseModel):
    q: str | None = None

    @model_validator(mode="before")
    @classmethod
    def once_called_query(cls, given: dict[str, object]) -> dict[str, object]:
        return {"q": given.get("query"), **given}


class Around(BaseModel):
    q: str | None = None

    @model_validator(mode="wrap")
    @classmethod
    def once_called_query(
        cls, given: dict[str, object], check: Callable[[dict[str, object]], "Around"]
    ) -> "Around":
        return check({"q": given.get("query"), **given})


class Built(BaseModel):
    q: str | None = None

    def __init__(self, **given: object) -> None:
        super().__init__(**{"q": given.get("query"), **given})


class Checked(Filters):
    @model_validator(mode="after")
    def sorted_by_something(self) -> "Checked":
        assert self.sort_by
        return self


class Anything(RootModel[dict[str, str]]):
    pass


def once_called_query(given: dict[str, object]) -> dict[str, object]:
    return {"q": given.get("query"), **given}


class OwnSchema(BaseModel):
    q: str | None = None

    @classmethod
    def __get_pydantic_core_schema__(
        cls, source: type[BaseModel], handler: GetCoreSchemaHandler
    ) -> CoreSchema:
        return core_schema.no_info_before_validator_function(once_called_query, handler(source))


class Unfinished(BaseModel):
    model_config = ConfigDict(alias_generator=str.title)

    # A name from further down the module: the model is not made until it is first used,
    # and until then nothing records what its fields are also called.
    then_by: "Later | None" = None


class Later(BaseModel):
    pass


def checked_the_old_way() -> type[BaseModel]:
    """A model with a validator of Pydantic 1's, which Pydantic 2 still runs."""
    with pytest.warns(PydanticDeprecatedSince20):

        class Old(BaseModel):
            q: str | None = None

            # Pydantic 1's, on purpose: Pydantic 2 runs it, and hands it the whole query.
            @pydantic.root_validator(pre=True)  # pyright: ignore[reportDeprecated]  # ty: ignore[deprecated]
            def renamed(cls, given: dict[str, object]) -> dict[str, object]:  # noqa: N805
                return once_called_query(given)

    return Old


class Either(BaseModel):
    q: Annotated[str | None, Field(validation_alias=AliasChoices("q", "query"))] = None


@pytest.mark.parametrize(
    "model",
    [Open, Shut, Renamed, Around, Built, Anything, OwnSchema, Either, BaseModel, Filters | None],
    ids=str,
)
def test_a_model_that_may_read_what_it_does_not_name_is_told_by_the_whole_query(
    model: object,
) -> None:
    assert query_read(a_model(model), None, frozenset()) is None
    # A validator that runs once the fields are checked is handed nothing but the fields.
    assert query_read(a_model(Checked), None, frozenset()) is not None


def test_a_model_is_told_by_the_whole_query_wherever_it_is_handed_more_than_its_fields() -> None:
    assert query_read(a_model(checked_the_old_way()), None, frozenset()) is None
    # A validator beside `Query()` is handed the whole query before the model is.
    beside = a_model(Filters, BeforeValidator(once_called_query))
    assert query_read(beside, None, frozenset()) is None
    assert not Unfinished.__pydantic_complete__
    assert query_read(a_model(Unfinished), None, frozenset()) is None
    # Two fields of one type, which Pydantic records once and refers to twice.
    assert query_read(a_model(Twice), None, frozenset()) == frozenset({"filters", "a", "b"})


class Twice(BaseModel):
    a: Later | None = None
    b: Later | None = None


def test_a_model_is_not_kept_from_a_parameter_it_reads_without_naming() -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/open")
    @kept.pages.response()
    async def opened(filters: Annotated[Open, Query()]) -> dict[str, object]:
        return filters.model_dump()

    @app.get("/renamed")
    @kept.pages.response()
    async def renamed(filters: Annotated[Renamed, Query()]) -> str | None:
        return filters.q

    @app.get("/shut")
    @kept.pages.response()
    async def shut(filters: Annotated[Shut, Query()]) -> str | None:
        return filters.q

    @app.get("/beside")
    @kept.pages.response()
    async def beside(
        filters: Annotated[Filters, BeforeValidator(once_called_query), Query()],
    ) -> str | None:
        return filters.q

    with TestClient(app) as client:
        assert [client.get(f"/beside?query={of}").json() for of in "ab"] == ["a", "b"]
        assert [client.get(f"/open?q=a&tag={of}").json()["tag"] for of in "xy"] == ["x", "y"]
        assert [client.get(f"/renamed?query={of}").json() for of in "ab"] == ["a", "b"]
        # A model that refuses what it does not name refuses it of every request.
        assert client.get("/shut?q=a").status_code == 200
        assert client.get("/shut?q=a&utm=1").status_code == 422


def test_a_name_a_parameter_is_also_read_under_counts_and_one_that_is_not_text_is_unknown() -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/named")
    @kept.pages.response()
    async def named(size: Annotated[int, Query(validation_alias="pageSize")] = 10) -> int:
        return size

    @app.get("/either")
    @kept.pages.response()
    async def either(
        size: Annotated[int, Query(validation_alias=AliasChoices("size", "s"))] = 10,
    ) -> int:
        return size

    with TestClient(app) as client:
        named_ones = ("/named?pageSize=5", "/named?pageSize=6", "/named?pageSize=5&utm=1")
        assert kept_for(client, *named_ones) == [False, False, True]
        assert kept_for(client, "/either?s=5", "/either?s=5&utm=1") == [False, False]


def test_what_an_app_put_in_place_of_a_dependency_is_what_is_read() -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/items")
    @kept.pages.response()
    async def items(paged: Paging) -> list[int]:
        return [*paged]

    def other(limit: int = 3) -> tuple[int, int]:
        return 1, limit

    with TestClient(app) as client:
        app.dependency_overrides[paging] = other
        assert client.get("/items?limit=4").json() == [1, 4]
        assert client.get("/items?limit=5").json() == [1, 5]
        assert kept_for(client, "/items?limit=4&page=9") == [True]  # `page` is read no more


def test_an_endpoint_that_is_a_dependency_elsewhere_still_reads_what_it_declares() -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/items")
    @kept.pages.response()
    async def items(q: str = "") -> str:
        return q

    def nothing() -> str:
        return ""

    # FastAPI calls what was put in its place where it is a dependency, never as the endpoint.
    app.dependency_overrides[items] = nothing
    with TestClient(app) as client:
        assert client.get("/items?q=a").json() == "a"
        assert client.get("/items?q=b").json() == "b"


def paged_to(page: int = 1) -> int:
    return page


def test_a_name_of_paceapis_on_a_parameter_of_the_apps_own_is_no_more_than_a_name() -> None:
    kept, app = Kept(), FastAPI()

    @app.get("/paged")
    @kept.pages.response()
    async def paged(_pace_caller: Annotated[int, Depends(paged_to)]) -> int:
        return _pace_caller

    def further(_pace_caller: Annotated[int, Depends(paged_to)]) -> int:
        return _pace_caller

    # The wrapper of this one adds a parameter of that name, for the caller key.
    with_caller = Kept(caller=by_header)

    @app.get("/further")
    @with_caller.pages.response()
    async def paged_further(page: Annotated[int, Depends(further)]) -> int:
        return page

    with TestClient(app) as client:
        for path in ("/paged", "/further"):
            assert [client.get(f"{path}?page={n}").json() for n in (1, 2)] == [1, 2]


def test_a_path_parameter_of_what_is_put_in_place_of_a_dependency_is_not_of_the_query() -> None:
    kept, app = Kept(), FastAPI()

    def original() -> str:
        return "original"

    def other(item_id: str, q: str = "a") -> str:
        return f"{item_id}:{q}"

    @app.get("/items/{item_id}")
    @kept.pages.response()
    async def item(item_id: str, made: Annotated[str, Depends(original)]) -> str:
        return f"{item_id} {made}"

    app.dependency_overrides[original] = other
    with TestClient(app) as client:
        assert client.get("/items/42?q=x").json() == "42 42:x"
        assert client.get("/items/42?q=y").json() == "42 42:y"
        # FastAPI hands `other` the 42 of the path, whatever the query calls an item_id.
        assert kept_for(client, "/items/42?q=x&item_id=1") == [True]


def test_a_scheme_put_in_place_of_a_dependency_reads_what_it_says_it_reads() -> None:
    kept, app = Kept(), FastAPI()

    def nobody() -> str | None:
        return None

    @app.get("/who")
    @kept.pages.response()
    async def who(given: Annotated[str | None, Depends(nobody)]) -> str | None:
        return given

    app.dependency_overrides[nobody] = APIKeyQuery(name="token", auto_error=False)
    with TestClient(app) as client:
        assert client.get("/who?token=a").json() == "a"
        assert client.get("/who?token=b").json() == "b"
        assert kept_for(client, "/who?token=a&utm=1") == [True]


def test_what_a_scheme_put_in_place_of_a_dependency_declares_is_read() -> None:
    kept, app = Kept(), FastAPI()

    def nobody() -> str | None:
        return None

    @app.get("/who")
    @kept.pages.response()
    async def who(given: Annotated[str | None, Depends(nobody)]) -> str | None:
        return given

    app.dependency_overrides[nobody] = Declaring()
    with TestClient(app) as client:
        assert [client.get(f"/who?token={of}").json() for of in "ab"] == ["a", "b"]
        assert kept_for(client, "/who?token=a&utm=1") == [True]


def test_a_route_that_is_not_fastapis_is_told_by_the_whole_query() -> None:
    kept = Kept()

    @kept.pages.response("hello")
    async def hello(request: Request) -> JSONResponse:
        return JSONResponse(request.query_params.get("name"))

    with TestClient(Starlette(routes=[Route("/hello", hello)])) as client:
        assert client.get("/hello?name=ada").json() == "ada"
        assert client.get("/hello?name=grace").json() == "grace"
