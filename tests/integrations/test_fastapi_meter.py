"""A meter as a FastAPI dependency: let the caller in, then count what the request cost."""

import sys
from typing import Annotated

import pytest
from fastapi import Depends, FastAPI, Header, WebSocket
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketDenialResponse

from paceapi import FixedWindow, Limiter, Meter, RequestHeader
from paceapi.errors import MissingKeyError
from paceapi.ratelimit.limiter import MeterDependency
from paceapi.testing import FrozenClock


def new_limiter() -> Limiter:
    return Limiter(clock=FrozenClock(), algorithm=FixedWindow())


def chat_app(limiter: Limiter, budget: MeterDependency) -> FastAPI:
    app = FastAPI()

    @app.post("/chat")
    async def chat(meter: Annotated[Meter, Depends(budget)], tokens: int = 40) -> dict[str, int]:
        charged = await meter.charge(tokens)  # known only once the work is done
        return {"left": charged.remaining}

    return app


def test_a_request_is_let_in_while_anything_is_left_and_charged_what_it_used() -> None:
    limiter = new_limiter()
    with TestClient(chat_app(limiter, limiter.meter("100/day"))) as client:
        replies = [client.post("/chat") for _ in range(4)]
    assert [reply.status_code for reply in replies] == [200, 200, 200, 429]
    # 40 at a time: the third request went 20 over, and the fourth is turned away at the door.
    assert [reply.json()["left"] for reply in replies[:3]] == [60, 20, 0]
    assert replies[3].json() == {"detail": "Rate limit exceeded. Try again in 86400 seconds."}
    assert replies[3].headers["retry-after"] == "86400"
    assert replies[3].headers["x-ratelimit-remaining"] == "0"


def test_one_unit_left_is_enough_to_be_let_in() -> None:
    limiter = new_limiter()
    with TestClient(chat_app(limiter, limiter.meter("100/day"))) as client:
        first = client.post("/chat", params={"tokens": 99})
        second = client.post("/chat", params={"tokens": 1})
        third = client.post("/chat", params={"tokens": 1})
    assert (first.status_code, second.status_code, third.status_code) == (200, 200, 429)


def test_the_headers_show_the_balance_on_the_way_in() -> None:
    limiter = new_limiter()
    with TestClient(chat_app(limiter, limiter.meter("100/day"))) as client:
        first, second = client.post("/chat"), client.post("/chat")
    assert (first.headers["x-ratelimit-limit"], first.headers["x-ratelimit-remaining"]) == (
        "100",
        "100",
    )
    assert second.headers["x-ratelimit-remaining"] == "60"


def test_each_route_has_a_budget_of_its_own_unless_they_share_a_scope() -> None:
    limiter = new_limiter()
    app = FastAPI()
    apart, shared = limiter.meter("1/day"), limiter.meter("1/day", scope="ai")

    async def use(meter: Meter) -> dict[str, bool]:
        return {"fitted": (await meter.hit()).allowed}

    @app.post("/a")
    async def a(meter: Annotated[Meter, Depends(apart)]) -> dict[str, bool]:
        return await use(meter)

    @app.post("/b")
    async def b(meter: Annotated[Meter, Depends(apart)]) -> dict[str, bool]:
        return await use(meter)

    @app.post("/c")
    async def c(meter: Annotated[Meter, Depends(shared)]) -> dict[str, bool]:
        return await use(meter)

    @app.post("/d")
    async def d(meter: Annotated[Meter, Depends(shared)]) -> dict[str, bool]:
        return await use(meter)

    with TestClient(app) as client:
        assert [client.post(path).status_code for path in ("/a", "/b")] == [200, 200]
        assert [client.post(path).status_code for path in ("/c", "/d")] == [200, 429]


def test_a_key_and_a_rate_from_dependencies_work_as_they_do_for_a_limit() -> None:
    limiter = new_limiter()

    async def plan(x_plan: Annotated[str, Header()] = "free") -> str:
        return "1000/day" if x_plan == "pro" else "50/day"

    budget = limiter.meter(plan, key=RequestHeader("X-Api-Key"))
    with TestClient(chat_app(limiter, budget)) as client:
        free = {"X-Api-Key": "f"}
        pro = {"X-Api-Key": "p", "X-Plan": "pro"}
        assert [client.post("/chat", headers=free).status_code for _ in range(3)] == [200, 200, 429]
        assert [client.post("/chat", headers=pro).status_code for _ in range(3)] == [200, 200, 200]


def test_a_key_that_names_nobody_follows_the_same_two_policies() -> None:
    limiter = new_limiter()
    strict = limiter.meter("100/day", key=RequestHeader("X-Api-Key"))
    with TestClient(chat_app(limiter, strict)) as client, pytest.raises(MissingKeyError):
        client.post("/chat")
    lenient = limiter.meter("100/day", key=RequestHeader("X-Api-Key"), on_missing_key="skip")
    with TestClient(chat_app(limiter, lenient)) as client:
        replies = [client.post("/chat") for _ in range(4)]
    assert [reply.status_code for reply in replies] == [200] * 4
    assert replies[0].json() == {"left": 100}  # nothing was counted for nobody


def test_a_disabled_limiter_meters_nothing() -> None:
    limiter = new_limiter()
    with TestClient(chat_app(limiter, limiter.meter("100/day"))) as client, limiter.disabled():
        replies = [client.post("/chat") for _ in range(4)]
    assert [reply.status_code for reply in replies] == [200] * 4
    assert "x-ratelimit-limit" not in replies[0].headers


def test_each_message_on_a_websocket_can_be_counted() -> None:
    limiter = new_limiter()
    app = FastAPI()
    connections = Depends(limiter.limit("2/minute"))
    messages = limiter.meter("3/minute", scope="messages")

    @app.websocket("/ws", dependencies=[connections])
    async def talk(websocket: WebSocket, meter: Annotated[Meter, Depends(messages)]) -> None:
        await websocket.accept()
        async for text in websocket.iter_text():
            allowed = (await meter.hit()).allowed
            await websocket.send_text(text.upper() if allowed else "slow down")

    with TestClient(app) as client:
        with client.websocket_connect("/ws") as socket:
            replies: list[str] = []
            for word in ("a", "b", "c", "d"):
                socket.send_text(word)
                replies.append(socket.receive_text())
        # Out of messages, the same caller is not let in again until one fits.
        with pytest.raises(WebSocketDenialResponse) as refused, client.websocket_connect("/ws"):
            raise AssertionError
    assert replies == ["A", "B", "C", "slow down"]
    assert refused.value.status_code == 429
    assert refused.value.headers["retry-after"] == "60"


def test_a_meter_explains_itself_when_fastapi_is_not_installed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "fastapi", None)
    monkeypatch.delitem(sys.modules, "paceapi.integrations.fastapi", raising=False)
    monkeypatch.delitem(sys.modules, "paceapi.integrations._dependencies", raising=False)
    monkeypatch.delitem(sys.modules, "paceapi.integrations._request_keys", raising=False)
    with pytest.raises(ImportError, match=r"Limiter\.meter\(\).*needs FastAPI installed"):
        Limiter().meter("100/day")


def test_mistakes_in_a_meter_are_refused_when_it_is_made() -> None:
    limiter = new_limiter()
    with pytest.raises(TypeError, match="at least one rate"):
        limiter.meter()
    with pytest.raises(ValueError, match="scope must not be empty"):
        limiter.meter("1/day", scope="")
    with pytest.raises(ValueError, match="on_missing_key must be"):
        limiter.meter("1/day", on_missing_key="ignore")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
