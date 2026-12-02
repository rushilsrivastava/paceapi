"""A request that costs more than a limit allows in all, where the cost comes from the request."""

from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from paceapi import FixedWindow, Limiter
from paceapi.testing import FrozenClock

NEVER = (
    "Rate limit exceeded. This request costs more than the limit of 100 allows in all, "
    "so waiting will not help."
)


def costing(limiter: Limiter, *rates: str) -> FastAPI:
    async def tokens(max_tokens: int = 1) -> int:
        return max_tokens

    app = FastAPI()

    @app.get("/generate", dependencies=[Depends(limiter.limit(*rates, cost=tokens))])
    async def generate() -> dict[str, str]:
        return {}

    return app


def test_a_request_that_costs_more_than_the_whole_limit_is_not_told_to_wait() -> None:
    # "Try again in 60 seconds" is not true of it, however long its caller waits.
    with TestClient(costing(Limiter(), "100/minute")) as client:
        answer = client.get("/generate", params={"max_tokens": 101})
        assert (answer.status_code, answer.json()) == (429, {"detail": NEVER})
        assert "retry-after" not in answer.headers  # no wait would help, so none is promised
        assert answer.headers["x-ratelimit-limit"] == "100"  # what the limit is, is still said
        # Nothing was counted for it, and what fits is let in.
        assert client.get("/generate", params={"max_tokens": 100}).status_code == 200


def test_a_cost_however_large_is_not_said_back() -> None:
    with TestClient(costing(Limiter(), "100/minute")) as client:
        answer = client.get("/generate", params={"max_tokens": "1" + "0" * 400})
    assert (answer.status_code, answer.json()) == (429, {"detail": NEVER})


def test_a_request_that_fits_the_limit_and_not_what_is_left_of_it_is_told_to_wait() -> None:
    limiter = Limiter(clock=FrozenClock(), algorithm=FixedWindow())
    with TestClient(costing(limiter, "100/minute")) as client:
        assert client.get("/generate", params={"max_tokens": 1}).status_code == 200
        answer = client.get("/generate", params={"max_tokens": 100})  # the whole limit: it can fit
    assert answer.json() == {"detail": "Rate limit exceeded. Try again in 60 seconds."}
    assert answer.headers["retry-after"] == "60"


def test_of_several_rates_it_is_enough_that_one_can_never_let_it_in() -> None:
    # The hour is used up and says to wait the longest, so its decision is the one shown.
    # The request still costs more than a minute allows in all, whenever it comes back.
    clock = FrozenClock()
    limiter = Limiter(clock=clock, algorithm=FixedWindow())
    with TestClient(costing(limiter, "100/minute", "1000/hour")) as client:
        for _ in range(10):
            assert client.get("/generate", params={"max_tokens": 100}).status_code == 200
            clock.advance(60)
        waits = client.get("/generate", params={"max_tokens": 50})
        never = client.get("/generate", params={"max_tokens": 500})
    assert "Try again in" in waits.json()["detail"]
    assert never.json() == {"detail": NEVER}
    assert "retry-after" not in never.headers
