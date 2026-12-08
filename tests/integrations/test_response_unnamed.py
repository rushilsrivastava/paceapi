"""A route kept by `@ns.response()` with no resource: its responses go under the endpoint's name."""

import functools
from collections.abc import Callable
from typing import cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.integrations.responses import Kept


def _forgetting(kept: Kept) -> FastAPI:
    """An app with a route that invalidates a resource of the pages by its name."""
    app = FastAPI()

    @app.delete("/kept/{resource}")
    async def forget(resource: str) -> None:
        await kept.pages.invalidate(resource)

    return app


def test_a_route_given_no_resource_is_kept_under_its_endpoints_name() -> None:
    kept = Kept()
    app = _forgetting(kept)

    @app.get("/items/{item_id}")
    @kept.pages.response()
    async def item(item_id: int) -> int:
        return kept.called()

    with TestClient(app) as client:
        assert client.get("/items/7").json() == 1
        assert client.get("/items/7").json() == 1
        client.delete("/kept/another")
        assert client.get("/items/7").json() == 1  # not what it is kept under
        client.delete("/kept/item")
        assert client.get("/items/7").json() == 2


def test_a_resource_that_is_given_comes_before_the_endpoints_name() -> None:
    kept = Kept()
    app = _forgetting(kept)

    @app.get("/items/{item_id}")
    @kept.pages.response("chart")
    async def item(item_id: int) -> int:
        return kept.called()

    with TestClient(app) as client:
        assert client.get("/items/7").json() == 1
        client.delete("/kept/item")
        assert client.get("/items/7").json() == 1
        client.delete("/kept/chart")
        assert client.get("/items/7").json() == 2


def test_two_endpoints_of_one_name_do_not_get_each_others_responses() -> None:
    kept, app = Kept(), FastAPI()

    def routes(path: str, says: str) -> None:
        @app.get(path)
        @kept.pages.response()
        async def listing() -> str:
            kept.called()
            return says

    routes("/charts", "charts")
    routes("/tables", "tables")
    with TestClient(app) as client:
        assert client.get("/charts").json() == "charts"
        assert client.get("/tables").json() == "tables"
        assert client.get("/charts").json() == "charts"
    assert kept.calls == 2


async def _plain(item_id: int) -> int:
    return item_id


class _Called:
    async def __call__(self, item_id: int) -> int:
        return item_id


@pytest.mark.parametrize(
    "nameless",
    [functools.partial(_plain, 1), _Called(), lambda: 1],
    ids=["a partial", "an object that is called", "a lambda"],
)
def test_an_endpoint_with_no_name_of_its_own_has_to_be_given_a_resource(
    nameless: Callable[..., object],
) -> None:
    kept = Kept()
    with pytest.raises(TypeError, match=r"has no name of its own.*Give response\(\) a resource"):
        kept.pages.response()(nameless)
    kept.pages.response("named")(nameless)  # given one, it is decorated as before


def test_the_decorator_written_without_its_parentheses_says_how_to_write_it() -> None:
    kept = Kept()

    async def item() -> int:
        return 1

    with pytest.raises(TypeError, match=r"given the endpoint item\(\) itself.*@.*\.response\(\)"):
        kept.pages.response(cast("str", item))  # what @pages.response comes to


def test_a_resource_that_is_not_text_is_still_refused() -> None:
    kept = Kept()
    with pytest.raises(TypeError, match="resource must be text; got 7"):
        kept.pages.response(cast("str", 7))
    with pytest.raises(ValueError, match="resource must not be empty"):
        kept.pages.response(" ")
