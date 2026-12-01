"""Counting only the requests that failed, as a login throttle does."""

import asyncio
from typing import TYPE_CHECKING, cast

import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from paceapi import FixedWindow, Limiter, RequestHeader
from paceapi.ratelimit.limiter import RateLimitDependency
from paceapi.testing import FrozenClock

if TYPE_CHECKING:
    from paceapi.ratelimit.limiter import CountPolicy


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


def test_a_failure_that_is_returned_and_not_raised_is_not_seen_by_a_dependency() -> None:
    # A dependency is told about an exception, and never sees a response. The Starlette
    # middleware and decorator see the status of every response, and count these too.
    limiter, _ = new_limiter()
    app, _ = login_app(limiter.limit("2/minute", count="failures"))
    with TestClient(app) as client:
        assert [client.post("/quiet-login").status_code for _ in range(5)] == [401] * 5


def test_being_turned_away_by_another_limit_is_not_a_failure() -> None:
    limiter, _ = new_limiter()
    app = FastAPI()
    failures = Depends(limiter.limit("2/minute", count="failures", scope="failures"))
    everything = Depends(limiter.limit("3/minute", scope="everything"))

    @app.post("/login", dependencies=[failures, everything])
    async def login() -> dict[str, str]:
        return {}

    with TestClient(app) as client:
        codes = [client.post("/login").status_code for _ in range(8)]
    # The limit on everything turns five away. Had those counted as failures, the other
    # limit would be used up as well, and say so in the headers of a later success.
    assert codes == [200, 200, 200, 429, 429, 429, 429, 429]
    left = asyncio.run(limiter.hit("ip:testclient", "2/minute", cost=0, scope="failures"))
    assert left.remaining == 2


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
    with pytest.raises(ValueError, match="400 to 599"):
        limiter.limit("3/minute", count="failures", failures={200})
    with pytest.raises(TypeError, match="whole numbers"):
        limiter.limit("3/minute", count="failures", failures=cast("set[int]", {"401"}))
    with pytest.raises(ValueError, match="at least one status"):
        limiter.limit("3/minute", count="failures", failures=set())
