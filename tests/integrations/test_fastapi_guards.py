"""Mistakes in a limit are caught when it is defined, and odd requests are handled plainly."""

import sys
import types
from typing import TYPE_CHECKING, cast

import pytest
from fastapi import Depends, FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import Request

from paceapi import FixedWindow, Limiter, MissingKeyError, client_ip, header
from paceapi.ratelimit.limiter import RateLimitDependency
from paceapi.testing import FrozenClock

if TYPE_CHECKING:
    from paceapi.keys import Key


def new_limiter() -> Limiter:
    return Limiter(clock=FrozenClock(), algorithm=FixedWindow())


def app_with(policy: RateLimitDependency) -> FastAPI:
    app = FastAPI()

    @app.get("/items", dependencies=[Depends(policy)])
    async def items() -> list[str]:
        return []

    return app


@pytest.mark.parametrize("rate", [5, None, b"5/minute", ["5/minute", "1/hour"], 1.5])
def test_a_rate_of_the_wrong_kind_fails_when_the_limit_is_defined(rate: object) -> None:
    # cast: values a type checker would reject, as untyped code can still pass them.
    with pytest.raises(TypeError, match="rate"):
        Limiter().limit(cast("str", rate))


@pytest.mark.parametrize("cost", [1.5, "2", None, True])
def test_a_cost_of_the_wrong_kind_fails_when_the_limit_is_defined(cost: object) -> None:
    with pytest.raises(TypeError, match="cost"):
        Limiter().limit("5/minute", cost=cast("int", cost))


def test_a_name_of_the_wrong_kind_fails_when_the_limit_is_defined() -> None:
    with pytest.raises(TypeError, match="name"):
        Limiter().limit("5/minute", name=cast("str", 5))


def test_a_key_that_cannot_be_called_fails_when_the_limit_is_defined() -> None:
    with pytest.raises(TypeError, match="key"):
        Limiter().limit("5/minute", key=cast("Key", "ip"))


def test_a_cost_that_could_never_fit_fails_when_the_limit_is_defined() -> None:
    with pytest.raises(ValueError, match="could never fit"):
        Limiter().limit("10/second", "2/minute", cost=3)
    assert callable(Limiter().limit("10/second", "3/minute", cost=3))


def test_a_key_parameter_without_a_type_fails_when_the_limit_is_defined() -> None:
    # FastAPI would read `request` as a query parameter and answer every request with a 422.
    with pytest.raises(TypeError, match=r"'request'.*request: Request"):
        Limiter().limit("5/minute", key=lambda request: "someone")  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]


def test_a_rate_or_cost_dependency_without_types_fails_when_the_limit_is_defined() -> None:
    # A parameter with no type is the whole point of this test.
    def plan(tier):  # type: ignore[no-untyped-def]  # noqa: ANN001, ANN202  # pyright: ignore[reportUnknownParameterType, reportMissingParameterType]
        raise NotImplementedError

    with pytest.raises(TypeError, match="'tier'"):
        Limiter().limit(plan)  # pyright: ignore[reportUnknownArgumentType]
    with pytest.raises(TypeError, match="'tier'"):
        Limiter().limit("5/minute", cost=plan)  # pyright: ignore[reportUnknownArgumentType]


def test_parameters_with_defaults_or_types_are_left_to_fastapi() -> None:
    def key(request: Request, tenant: str = "none", *rest: str, **more: str) -> str:
        raise NotImplementedError

    assert callable(Limiter().limit("5/minute", key=key))


@pytest.mark.parametrize("blank", ["", "   "])
def test_a_blank_key_is_treated_as_no_key_and_never_as_a_shared_bucket(blank: str) -> None:
    async def nobody() -> str:
        return blank

    with (
        TestClient(app_with(new_limiter().limit("1/minute", key=nobody))) as client,
        pytest.raises(MissingKeyError, match="GET /items"),
    ):
        client.get("/items")


def test_a_disabled_limiter_does_not_ask_who_is_calling() -> None:
    limiter = new_limiter()
    app = app_with(limiter.limit("1/minute", key=header("X-API-Key")))
    with TestClient(app) as client, limiter.disabled():
        replies = [client.get("/items") for _ in range(3)]  # no header, so no key
    assert [reply.status_code for reply in replies] == [200, 200, 200]
    assert not any("x-ratelimit-limit" in reply.headers for reply in replies)


def test_a_missing_address_is_explained_in_its_own_words() -> None:
    limiter = new_limiter()
    app = app_with(limiter.limit("1/minute"))

    async def over_a_unix_socket() -> None:
        return None

    app.dependency_overrides[client_ip] = over_a_unix_socket
    with (
        TestClient(app) as client,
        pytest.raises(MissingKeyError, match=r"no address.*Unix socket.*header\('X-Real-IP'\)"),
    ):
        client.get("/items")


def test_a_handler_for_starlettes_http_exception_receives_the_429() -> None:
    app = app_with(new_limiter().limit("1/minute"))

    @app.exception_handler(StarletteHTTPException)
    async def envelope(_: Request, error: StarletteHTTPException) -> JSONResponse:
        body = {"error": {"status": error.status_code, "message": error.detail}}
        return JSONResponse(body, status_code=error.status_code, headers=error.headers)

    with TestClient(app) as client:
        client.get("/items")
        denied = client.get("/items")
    assert denied.status_code == 429
    assert denied.json()["error"]["status"] == 429
    assert denied.headers["retry-after"] == "60"


def test_a_fastapi_that_fails_to_import_is_not_reported_as_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broken = types.ModuleType("fastapi")  # installed, but without what paceapi needs from it
    monkeypatch.setitem(sys.modules, "fastapi", broken)
    monkeypatch.delitem(sys.modules, "paceapi.integrations.fastapi", raising=False)
    with pytest.raises(ImportError, match="cannot import name 'Depends'"):
        Limiter().limit("1/minute")


def test_a_fastapi_missing_one_of_its_own_dependencies_says_which(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing(name: str) -> object:
        msg = "No module named 'pydantic'"
        raise ModuleNotFoundError(msg, name="pydantic")

    broken = types.ModuleType("fastapi")
    monkeypatch.setattr(broken, "__getattr__", missing, raising=False)
    monkeypatch.setitem(sys.modules, "fastapi", broken)
    monkeypatch.delitem(sys.modules, "paceapi.integrations.fastapi", raising=False)
    with pytest.raises(ModuleNotFoundError, match="pydantic"):
        Limiter().limit("1/minute")
