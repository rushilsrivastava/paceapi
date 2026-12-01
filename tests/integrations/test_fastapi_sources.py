"""Keys, rates and costs that come from the app's own dependencies."""

from dataclasses import dataclass
from typing import Annotated, cast

import pytest
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.testclient import TestClient

from paceapi import MINUTE, FixedWindow, Limiter, Rate
from paceapi.keys import client_ip, combine, first_of
from paceapi.ratelimit.limiter import RateLimitDependency, RateSource
from paceapi.testing import FrozenClock
from tests.integrations import future_annotations_app


@dataclass(frozen=True)
class User:
    id: int
    plan: str


AUTH_CALLS: list[str] = []


def optional_user(authorization: Annotated[str | None, Header()] = None) -> User | None:
    AUTH_CALLS.append(authorization or "")
    if authorization is None:
        return None
    return User(int(authorization), "pro" if authorization == "7" else "free")


def current_user(user: Annotated[User | None, Depends(optional_user)]) -> User:
    if user is None:
        raise HTTPException(401, "Not signed in")
    return user


def user_key(user: Annotated[User, Depends(current_user)]) -> str:
    return f"user:{user.id}"


def optional_user_key(user: Annotated[User | None, Depends(optional_user)]) -> str | None:
    return None if user is None else f"user:{user.id}"


def plan_rate(user: Annotated[User, Depends(current_user)]) -> Rate:
    return Rate(3, MINUTE) if user.plan == "pro" else Rate(1, MINUTE)


def new_limiter() -> Limiter:
    return Limiter(clock=FrozenClock(), algorithm=FixedWindow())


def app_with(policy: RateLimitDependency) -> FastAPI:
    app = FastAPI()

    @app.get("/reports", dependencies=[Depends(policy)])
    async def reports() -> str:
        return "ok"

    return app


def codes(client: TestClient, count: int, *, user: str | None = None) -> list[int]:
    headers = {} if user is None else {"authorization": user}
    return [client.get("/reports", headers=headers).status_code for _ in range(count)]


def test_a_limit_can_be_counted_per_signed_in_user() -> None:
    with TestClient(app_with(new_limiter().limit("1/minute", key=user_key))) as client:
        assert codes(client, 2, user="1") == [200, 429]
        assert codes(client, 1, user="2") == [200]


def test_the_apps_auth_runs_once_however_many_things_depend_on_it() -> None:
    app = FastAPI()
    policy = new_limiter().limit(plan_rate, key=user_key)

    @app.get("/me", dependencies=[Depends(policy)])
    async def me(user: Annotated[User, Depends(current_user)]) -> int:
        return user.id

    AUTH_CALLS.clear()
    with TestClient(app) as client:
        assert client.get("/me", headers={"authorization": "1"}).json() == 1
    assert AUTH_CALLS == ["1"]


def test_a_request_the_apps_auth_refuses_is_not_counted() -> None:
    with TestClient(app_with(new_limiter().limit("1/minute", key=user_key))) as client:
        assert codes(client, 3) == [401, 401, 401]
        assert codes(client, 1, user="1") == [200]


def test_the_rate_can_depend_on_who_is_asking() -> None:
    with TestClient(app_with(new_limiter().limit(plan_rate, key=user_key))) as client:
        assert codes(client, 2, user="1") == [200, 429]
        assert codes(client, 4, user="7") == [200, 200, 200, 429]


def test_a_rate_source_may_be_async_and_return_several_rates() -> None:
    async def burst_and_sustained() -> list[str]:
        return ["2/second", "3/minute"]

    limiter = Limiter(clock=(clock := FrozenClock()), algorithm=FixedWindow())
    with TestClient(app_with(limiter.limit(burst_and_sustained))) as client:
        assert codes(client, 3) == [200, 200, 429]  # the per-second rate bites first
        clock.advance(1)
        assert codes(client, 2) == [200, 429]  # then the per-minute rate does


def test_the_cost_can_come_from_a_dependency() -> None:
    def weight() -> int:
        return 4

    with TestClient(app_with(new_limiter().limit("10/minute", cost=weight))) as client:
        responses = [client.get("/reports") for _ in range(3)]
    assert [response.status_code for response in responses] == [200, 200, 429]
    assert [r.headers["x-ratelimit-remaining"] for r in responses] == ["6", "2", "2"]


def test_first_of_covers_callers_the_first_key_does_not_know() -> None:
    policy = new_limiter().limit("1/minute", key=first_of(optional_user_key, client_ip))
    app = app_with(policy)
    with (
        TestClient(app, client=("203.0.113.7", 50000)) as here,
        TestClient(app, client=("203.0.113.8", 50000)) as there,
    ):
        assert codes(here, 2, user="1") == [200, 429]  # counted as user 1
        assert codes(here, 2) == [200, 429]  # anonymous at this address: a separate bucket
        assert codes(there, 1) == [200]  # anonymous somewhere else: another one
        assert codes(there, 1, user="1") == [429]  # user 1 again, from a new address


def test_combine_counts_each_pairing_separately() -> None:
    key = combine(optional_user_key, client_ip)
    policy = new_limiter().limit("1/minute", key=key, on_missing_key="skip")
    app = app_with(policy)
    with (
        TestClient(app, client=("203.0.113.7", 50000)) as here,
        TestClient(app, client=("203.0.113.8", 50000)) as there,
    ):
        assert codes(here, 2, user="1") == [200, 429]
        assert codes(there, 1, user="1") == [200]  # same user, another address
        assert codes(here, 3) == [200, 200, 200]  # no user, so no key, so not limited


def test_dependency_overrides_reach_the_key() -> None:
    app = app_with(new_limiter().limit("1/minute", key=user_key))
    app.dependency_overrides[optional_user] = lambda: User(99, "free")
    with TestClient(app) as client:
        assert codes(client, 2) == [200, 429]  # no credentials sent, yet a user was found


def test_keys_and_rates_defined_under_string_annotations_resolve() -> None:
    with TestClient(future_annotations_app.create_app(new_limiter())) as client:
        assert codes(client, 2, user="1") == [200, 429]
        assert codes(client, 4, user="7") == [200, 200, 200, 429]


def test_a_rate_source_cannot_be_mixed_with_other_rates() -> None:
    with pytest.raises(TypeError, match="on its own"):
        Limiter().limit(plan_rate, "5/minute")


def test_a_rate_source_must_return_rates() -> None:
    def nonsense() -> int:
        return 5

    # cast: a source with the wrong return type, as untyped code could pass.
    policy = new_limiter().limit(cast("RateSource", nonsense))
    with TestClient(app_with(policy)) as client, pytest.raises(TypeError, match="rate source"):
        client.get("/reports")


@pytest.mark.parametrize("compose", [first_of, combine])
def test_composing_needs_at_least_two_keys(compose: object) -> None:
    assert callable(compose)
    with pytest.raises(TypeError, match="at least two keys"):
        compose(client_ip)


def test_a_cost_no_rate_could_allow_turns_away_that_request_and_nobody_else() -> None:
    # The cost comes from the query string. If the store choked on it, the limiter would
    # take the store for down, and by default that lets requests through.
    limiter = new_limiter()

    async def tokens(max_tokens: int = 1) -> int:
        return max_tokens

    app = FastAPI()

    @app.get("/generate", dependencies=[Depends(limiter.limit("3/minute", cost=tokens))])
    async def generate() -> dict[str, str]:
        return {}

    with TestClient(app) as client:
        assert client.get("/generate", params={"max_tokens": "1" + "0" * 400}).status_code == 429
        codes = [client.get("/generate").status_code for _ in range(4)]
    assert codes == [200, 200, 200, 429]
