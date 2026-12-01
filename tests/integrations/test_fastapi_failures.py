"""Counting only the requests that failed, as a login throttle does."""

import asyncio
import contextlib
from typing import TYPE_CHECKING, cast

import fastapi
import pytest
from fastapi import Depends, FastAPI, HTTPException, WebSocket
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from pydantic import BaseModel
from starlette.requests import ClientDisconnect
from starlette.websockets import WebSocketDisconnect

from paceapi import FixedWindow, Limiter, RequestHeader, TokenBucket
from paceapi.observe import DecisionEvent, StoreErrorEvent
from paceapi.ratelimit.limiter import RateLimitDependency
from paceapi.testing import FrozenClock
from tests.integrations.moments import ADDRESS, CrossesTheMinute, give_up

if TYPE_CHECKING:
    from paceapi.ratelimit.limiter import CountPolicy

SCOPE = "logins"

TOLD_ABOUT_VALIDATION = tuple(int(part) for part in fastapi.__version__.split(".")[:2]) >= (0, 118)
"""Before FastAPI 0.118 a dependency is not told that the request's body could not be read."""


def new_limiter() -> tuple[Limiter, FrozenClock]:
    clock = FrozenClock()
    return Limiter(clock=clock, algorithm=FixedWindow()), clock


def login_app(attempts: RateLimitDependency) -> tuple[FastAPI, list[str]]:
    """An app whose login answers as the `outcome` parameter says, and notes that it ran."""
    app = FastAPI()
    ran: list[str] = []

    @app.post("/login", dependencies=[Depends(attempts)])
    async def login(outcome: str = "ok") -> dict[str, str]:
        ran.append(outcome)
        if outcome == "wrong password":
            raise HTTPException(status_code=401, detail="Wrong password.")
        if outcome == "bad request":
            raise HTTPException(status_code=400, detail="No password.")
        if outcome == "gone away":
            raise ClientDisconnect
        if outcome == "no such user":
            raise HTTPException(status_code=404, detail="No such user.")
        if outcome == "told to slow down":
            raise HTTPException(status_code=429, detail="The directory is busy.")
        if outcome == "broken":
            msg = "the user table is on fire"
            raise RuntimeError(msg)
        return {"signed in": "yes"}

    @app.post("/quiet-login", dependencies=[Depends(attempts)])
    async def quiet_login() -> JSONResponse:
        return JSONResponse({"detail": "Wrong password."}, status_code=401)

    return app, ran


def attempt(client: TestClient, outcome: str = "ok") -> int:
    return client.post("/login", params={"outcome": outcome}).status_code


def left(limiter: Limiter, rate: str = "2/minute") -> int:
    """How many failures the caller has left in `SCOPE`, asked without counting anything."""
    return asyncio.run(limiter.hit("ip:testclient", rate, cost=0, scope=SCOPE)).remaining


def test_successes_count_nothing_however_many_there_are() -> None:
    limiter, _ = new_limiter()
    app, _ = login_app(limiter.limit("3/minute", count="failures"))
    with TestClient(app) as client:
        assert [attempt(client) for _ in range(10)] == [200] * 10
        assert [attempt(client, "wrong password") for _ in range(3)] == [401] * 3


def test_after_as_many_failures_as_the_limit_the_next_request_is_turned_away_at_the_door() -> None:
    limiter, clock = new_limiter()
    app, ran = login_app(limiter.limit("3/minute", count="failures"))
    with TestClient(app) as client:
        assert [attempt(client, "wrong password") for _ in range(3)] == [401, 401, 401]
        refused = client.post("/login")  # even the right password has to wait now
        again = client.post("/login")
        assert (refused.status_code, again.status_code) == (429, 429)
        assert len(ran) == 3  # the endpoint was not asked a fourth time
        # Being turned away is not a failure, so the wait does not grow.
        assert refused.headers["retry-after"] == again.headers["retry-after"] == "60"
        clock.advance(60)
        assert attempt(client) == 200


def test_a_success_does_not_wipe_the_failures_before_it() -> None:
    limiter, _ = new_limiter()
    app, _ = login_app(limiter.limit("3/minute", count="failures"))
    with TestClient(app) as client:
        outcomes = ["wrong password", "wrong password", "ok", "wrong password", "ok"]
        assert [attempt(client, outcome) for outcome in outcomes] == [401, 401, 200, 401, 429]


def test_the_headers_say_how_many_failures_are_left() -> None:
    limiter, _ = new_limiter()
    app, _ = login_app(limiter.limit("3/minute", count="failures"))
    with TestClient(app) as client:
        first = client.post("/login")
        attempt(client, "wrong password")
        later = client.post("/login")
    assert (first.headers["x-ratelimit-limit"], first.headers["x-ratelimit-remaining"]) == (
        "3",
        "3",
    )
    assert later.headers["x-ratelimit-remaining"] == "2"


def test_which_statuses_are_failures_can_be_said() -> None:
    limiter, _ = new_limiter()
    app, _ = login_app(limiter.limit("2/minute", count="failures", failures={401, 403}))
    with TestClient(app) as client:
        assert [attempt(client, "no such user") for _ in range(5)] == [404] * 5  # not counted
        assert [attempt(client, "wrong password") for _ in range(3)] == [401, 401, 429]


def test_an_error_nobody_handled_is_a_failure_of_status_500() -> None:
    limiter, _ = new_limiter()
    app, _ = login_app(limiter.limit("2/minute", count="failures"))
    with TestClient(app, raise_server_exceptions=False) as client:
        assert [attempt(client, "broken") for _ in range(3)] == [500, 500, 429]
    only_logins, _ = new_limiter()
    app, _ = login_app(only_logins.limit("2/minute", count="failures", failures={401}))
    with TestClient(app, raise_server_exceptions=False) as client:
        assert [attempt(client, "broken") for _ in range(3)] == [500, 500, 500]


def test_a_failure_counts_for_as_much_as_the_cost_says() -> None:
    limiter, _ = new_limiter()
    app, _ = login_app(limiter.limit("4/minute", count="failures", cost=2))
    with TestClient(app) as client:
        assert [attempt(client, "wrong password") for _ in range(3)] == [401, 401, 429]


def test_a_failure_that_costs_more_than_is_left_is_counted_all_the_same() -> None:
    limiter, _ = new_limiter()
    app, _ = login_app(limiter.limit("3/minute", count="failures", cost=2))
    with TestClient(app) as client:
        # The second failure costs two with one left. It is counted in full, so the caller
        # is out, where a cost that had to fit would have left one and let the third in.
        assert [attempt(client, "wrong password") for _ in range(3)] == [401, 401, 429]


def test_a_cost_of_zero_looks_and_never_counts() -> None:
    # How one route turns away a caller who is out of failures without adding to them.
    limiter, _ = new_limiter()
    app, _ = login_app(limiter.limit("2/minute", count="failures", scope=SCOPE))
    looking = limiter.limit("2/minute", count="failures", cost=0, scope=SCOPE)

    @app.post("/reset", dependencies=[Depends(looking)])
    async def reset() -> None:
        raise HTTPException(status_code=401)

    with TestClient(app) as client:
        assert [client.post("/reset").status_code for _ in range(4)] == [401] * 4
        assert [attempt(client, "wrong password") for _ in range(2)] == [401, 401]
        assert client.post("/reset").status_code == 429


def test_a_cost_that_is_not_a_whole_number_is_refused_before_the_endpoint_runs() -> None:
    limiter, _ = new_limiter()

    async def weight() -> int:
        return cast("int", "2")

    app, ran = login_app(limiter.limit("4/minute", count="failures", cost=weight))
    with TestClient(app) as client, pytest.raises(TypeError, match="cost must be a whole number"):
        attempt(client)  # even a request that would have worked: the mistake shows at once
    assert ran == []


class Told:
    """An observer that keeps what it was told about decisions."""

    def __init__(self) -> None:
        self.events: list[tuple[int, bool, bool]] = []

    def on_decision(self, event: DecisionEvent) -> None:
        self.events.append((event.cost, event.forced, event.decision.allowed))

    def on_store_error(self, event: StoreErrorEvent) -> None:
        raise AssertionError(event)


def test_observers_are_told_of_a_look_and_then_of_a_failure_counted_by_force() -> None:
    told = Told()
    limiter = Limiter(clock=FrozenClock(), algorithm=FixedWindow(), observers=[told])
    app, _ = login_app(limiter.limit("1/minute", count="failures"))
    with TestClient(app) as client:
        assert attempt(client) == 200
        assert attempt(client, "wrong password") == 401
        assert attempt(client) == 429
    assert told.events == [
        (0, False, True),  # a success: one look, and nothing counted
        (0, False, True),  # a failure: a look on the way in,
        (1, True, True),  # and the failure itself, counted whether or not it fits
        (0, False, True),  # turned away: nothing is left, though the caller is not in debt,
        (1, False, False),  # so the look asks when one would fit, and is told no
    ]


def test_a_status_of_400_is_the_first_that_is_a_failure() -> None:
    limiter, _ = new_limiter()
    app, _ = login_app(limiter.limit("2/minute", count="failures"))
    with TestClient(app) as client:
        assert [attempt(client, "bad request") for _ in range(3)] == [400, 400, 429]


def test_a_failure_that_is_returned_and_not_raised_is_not_seen_by_a_dependency() -> None:
    # A dependency is told about an exception, and never sees a response. The Starlette
    # middleware and decorator see the status of every response, and count these too.
    limiter, _ = new_limiter()
    app, _ = login_app(limiter.limit("2/minute", count="failures"))
    with TestClient(app) as client:
        assert [client.post("/quiet-login").status_code for _ in range(5)] == [401] * 5


@pytest.mark.parametrize("statuses", [None, {429}], ids=["any error", "429 listed"])
def test_being_turned_away_by_another_limit_is_not_a_failure(statuses: set[int] | None) -> None:
    limiter, _ = new_limiter()
    app = FastAPI()
    failures = Depends(limiter.limit("2/minute", count="failures", failures=statuses, scope=SCOPE))
    everything = Depends(limiter.limit("3/minute", scope="everything"))

    @app.post("/login", dependencies=[failures, everything])
    async def login() -> dict[str, str]:
        return {}

    with TestClient(app) as client:
        codes = [client.post("/login").status_code for _ in range(8)]
    # The limit on everything turns five away. Had those counted as failures, even where a
    # 429 is one, the other limit would be used up as well.
    assert codes == [200, 200, 200, 429, 429, 429, 429, 429]
    assert left(limiter) == 2


def test_the_limits_own_429_is_never_a_failure_even_where_429_is_listed() -> None:
    # A token bucket makes a caller wait longer for everything counted against them, so a
    # refusal that counted would show in the next one's Retry-After.
    limiter = Limiter(clock=FrozenClock(), algorithm=TokenBucket())
    app, _ = login_app(limiter.limit("2/minute", count="failures", failures={401, 429}))
    with TestClient(app) as client:
        assert [attempt(client, "wrong password") for _ in range(2)] == [401, 401]
        refused = [client.post("/login") for _ in range(4)]
    assert [response.status_code for response in refused] == [429] * 4
    assert [response.headers["retry-after"] for response in refused] == ["30"] * 4


def test_a_caller_who_goes_away_has_not_failed() -> None:
    limiter, _ = new_limiter()
    app, _ = login_app(limiter.limit("2/minute", count="failures", scope=SCOPE))
    with TestClient(app, raise_server_exceptions=False) as client:
        for _ in range(3):
            attempt(client, "gone away")
    assert left(limiter) == 2


def test_a_websocket_that_its_caller_closes_has_not_failed() -> None:
    limiter, _ = new_limiter()
    app = FastAPI()
    connections = limiter.limit("2/minute", count="failures", scope=SCOPE)

    @app.websocket("/ws", dependencies=[Depends(connections)])
    async def talk(websocket: WebSocket) -> None:
        await websocket.accept()
        while True:  # until the caller closes, which ends this with WebSocketDisconnect
            await websocket.send_text((await websocket.receive_text()).upper())

    def talk_and_close(client: TestClient) -> None:
        with client.websocket_connect("/ws") as socket:
            socket.send_text("hello")
            assert socket.receive_text() == "HELLO"

    with TestClient(app) as client:
        for _ in range(3):
            # The test client hands back what escaped the endpoint, in most of its versions.
            with contextlib.suppress(WebSocketDisconnect):
                talk_and_close(client)
    assert left(limiter) == 2


@pytest.mark.anyio
async def test_a_request_that_is_cancelled_is_not_a_failure() -> None:
    limiter, _ = new_limiter()
    app = FastAPI()
    running = asyncio.Event()

    attempts = limiter.limit("2/minute", count="failures", scope=SCOPE)

    @app.post("/login", dependencies=[Depends(attempts)])
    async def login() -> None:
        running.set()
        await asyncio.Event().wait()

    await give_up(app, "/login", running)
    counted = await limiter.hit(ADDRESS, "2/minute", cost=0, scope=SCOPE)
    assert counted.remaining == 2


@pytest.mark.parametrize(("cost", "then_left"), [(0, 3), (1, 3), (2, 2)])
def test_a_unit_counted_while_looking_is_not_counted_again(cost: int, then_left: int) -> None:
    # For a caller at the limit the look asks twice. If the minute ends in between, the
    # second question has counted one unit and let the caller in. A failure then counts
    # for the rest of its cost, if there is any, and no more.
    clock = CrossesTheMinute()
    limiter = Limiter(clock=clock, algorithm=FixedWindow())
    asyncio.run(limiter.hit("ip:testclient", "4/minute", cost=4, scope=SCOPE))
    app, _ = login_app(limiter.limit("4/minute", count="failures", cost=cost, scope=SCOPE))
    with TestClient(app) as client:
        assert attempt(client) == 429
        clock.cross_after(1)
        assert attempt(client, "wrong password") == 401
    assert left(limiter, "4/minute") == then_left


class Credentials(BaseModel):
    username: str
    password: str


def test_a_body_that_cannot_be_read_is_a_422_and_never_a_500() -> None:
    def refusals(statuses: set[int]) -> list[int]:
        limiter, _ = new_limiter()
        app = FastAPI()
        attempts = limiter.limit("2/minute", count="failures", failures=statuses)

        @app.post("/login", dependencies=[Depends(attempts)])
        async def login(credentials: Credentials) -> dict[str, str]:
            return {"signed in as": credentials.username}

        with TestClient(app) as client:
            return [client.post("/login", json={}).status_code for _ in range(3)]

    assert refusals({500}) == [422, 422, 422]
    assert refusals({422}) == ([422, 422, 429] if TOLD_ABOUT_VALIDATION else [422, 422, 422])


def test_being_told_to_slow_down_is_not_a_failure_unless_it_is_listed() -> None:
    limiter, _ = new_limiter()
    app, _ = login_app(limiter.limit("2/minute", count="failures"))
    with TestClient(app) as client:
        assert [attempt(client, "told to slow down") for _ in range(4)] == [429] * 4
        assert attempt(client) == 200
    listing, _ = new_limiter()
    app, ran = login_app(listing.limit("2/minute", count="failures", failures={429}))
    with TestClient(app) as client:
        assert [attempt(client, "told to slow down") for _ in range(3)] == [429] * 3
    assert len(ran) == 2  # the third 429 was the limit's own


def test_a_limit_that_does_not_apply_counts_no_failures_either() -> None:
    limiter, _ = new_limiter()
    app, _ = login_app(limiter.limit("2/minute", count="failures"))
    with TestClient(app) as client:
        with limiter.disabled():
            assert attempt(client) == 200
            assert [attempt(client, "wrong password") for _ in range(5)] == [401] * 5
        # Nothing was held against the caller while the limiter was off.
        assert [attempt(client, "wrong password") for _ in range(3)] == [401, 401, 429]
    nameless, _ = new_limiter()
    skipping = nameless.limit(
        "2/minute", count="failures", key=RequestHeader("X-Device"), on_missing_key="skip"
    )
    app, _ = login_app(skipping)
    with TestClient(app) as client:
        assert [attempt(client, "wrong password") for _ in range(5)] == [401] * 5


def test_mistakes_in_the_option_are_refused_when_the_limit_is_made() -> None:
    limiter, _ = new_limiter()
    with pytest.raises(ValueError, match="count must be 'all' or 'failures'"):
        limiter.limit("3/minute", count=cast("CountPolicy", "everything"))
    with pytest.raises(ValueError, match="failures only means something with count='failures'"):
        limiter.limit("3/minute", failures={401})
    for not_an_error in (200, 399, 600):
        with pytest.raises(ValueError, match="400 to 599"):
            limiter.limit("3/minute", count="failures", failures={not_an_error})
    limiter.limit("3/minute", count="failures", failures={400, 599})  # the two ends are in
    with pytest.raises(TypeError, match="whole numbers"):
        limiter.limit("3/minute", count="failures", failures={True})
    for not_a_set in (401, "401"):
        with pytest.raises(TypeError, match="failures must be a set of statuses"):
            limiter.limit("3/minute", count="failures", failures=cast("set[int]", not_a_set))
    with pytest.raises(TypeError, match="whole numbers"):
        limiter.limit("3/minute", count="failures", failures=cast("set[int]", {"401"}))
    with pytest.raises(ValueError, match="at least one status"):
        limiter.limit("3/minute", count="failures", failures=set())
