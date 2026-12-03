"""Options of a rate limit, as the docs show them: each is set here and seen to act.

The marked sections are included in the pages under docs/learn/. Every test
fails if the option it shows is left out, or left at its default.
"""

from dataclasses import dataclass
from typing import Annotated

import pytest
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.testclient import TestClient
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from pydantic import BaseModel
from starlette.applications import Starlette
from starlette.authentication import AuthCredentials, AuthenticationBackend, SimpleUser
from starlette.middleware import Middleware
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.requests import HTTPConnection, Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from paceapi import (
    ClientIP,
    FixedWindow,
    Limiter,
    MemoryStore,
    Meter,
    RateLimitExceeded,
    RequestHeader,
    XRateLimitHeaders,
    authenticated_user,
)
from paceapi.integrations.otel import OTelObserver
from paceapi.integrations.starlette import RateLimitMiddleware
from paceapi.testing import FrozenClock
from tests.integrations.test_fastapi_guards import over_a_unix_socket
from tests.integrations.test_otel import DECISIONS, points
from tests.ratelimit.failing import Switchable


@dataclass(frozen=True)
class Settings:
    """A stand-in for an app's configuration, here with rate limits switched off."""

    rate_limits_on: bool = False


settings = Settings()


@dataclass(frozen=True)
class Customer:
    """A stand-in for a row of your customers table."""

    name: str
    plan: str


CUSTOMERS = {"acme-key": Customer("acme", "metered"), "globex-key": Customer("globex", "unlimited")}
OWNERS = {7: "ada"}  # a stand-in for your documents table: who owns which


class Reply(BaseModel):
    text: str
    tokens: int


async def ask_the_model(prompt: str) -> Reply:
    """A stand-in for a real model, which says how many tokens a reply used."""
    return Reply(text=prompt.upper(), tokens=400)


async def current_customer(x_api_key: Annotated[str | None, Header()] = None) -> Customer:
    """A stand-in for your authentication: the customer an API key belongs to."""
    customer = CUSTOMERS.get(x_api_key or "")
    if customer is None:
        raise HTTPException(401, "Unknown API key")
    return customer


class TokenAuth(AuthenticationBackend):
    """A stand-in for real authentication: the token is the user's name."""

    async def authenticate(self, conn: HTTPConnection) -> tuple[AuthCredentials, SimpleUser] | None:
        token = conn.headers.get("Authorization", "").removeprefix("Bearer ")
        return (AuthCredentials(["authenticated"]), SimpleUser(token)) if token else None


async def ok(request: Request) -> JSONResponse:
    return JSONResponse({"path": request.url.path})


def new_limiter() -> Limiter:
    """A limiter whose clock stands still, counting in windows that begin when it does."""
    return Limiter(clock=FrozenClock(), algorithm=FixedWindow())


@pytest.mark.anyio
async def test_a_prefix_keeps_an_apps_counts_apart_from_the_next_apps_in_one_store() -> None:
    store = MemoryStore()  # which stands in for the Redis both apps share
    # --8<-- [start:prefix]
    # Every key this app stores begins with "billing", so another app on the
    # same Redis keeps counts of its own, even for the same caller.
    limiter = Limiter(store, prefix="billing")
    # --8<-- [end:prefix]
    another = Limiter(store)
    assert (await limiter.hit("user:1", "1/minute")).allowed
    assert not (await limiter.hit("user:1", "1/minute")).allowed
    assert (await another.hit("user:1", "1/minute")).allowed  # not counted with billing's


@pytest.mark.anyio
async def test_a_limiter_that_is_switched_off_allows_everything_until_it_is_switched_on() -> None:
    # --8<-- [start:enabled]
    limiter = Limiter(enabled=settings.rate_limits_on)
    # --8<-- [end:enabled]
    assert [(await limiter.hit("user:1", "1/minute")).allowed for _ in range(3)] == [True] * 3

    # --8<-- [start:enabled-setter]
    limiter.enabled = True  # takes effect from the next request on
    # --8<-- [end:enabled-setter]
    assert [(await limiter.hit("user:1", "1/minute")).allowed for _ in range(2)] == [True, False]


def test_a_limiter_told_to_deny_turns_requests_away_while_its_store_is_down() -> None:
    store = Switchable()  # which stands in for a Redis store, and can be taken down
    # --8<-- [start:deny]
    # Fail closed: a request that no store can count is turned away with a 429.
    limiter = Limiter(store, on_store_error="deny")
    # --8<-- [end:deny]
    app = FastAPI()

    @app.get("/search", dependencies=[Depends(limiter.limit("100/minute"))])
    async def search() -> dict[str, list[str]]:
        return {"results": []}

    with TestClient(app) as client:
        assert client.get("/search").status_code == 200
        store.down = True
        refused = client.get("/search")
        assert (refused.status_code, refused.headers["retry-after"]) == (429, "1")
        store.down = False
        assert client.get("/search").status_code == 200


@pytest.mark.anyio
async def test_a_hit_counts_for_its_cost_or_for_nothing_if_that_does_not_fit() -> None:
    limiter = new_limiter()

    # --8<-- [start:hit-cost]
    async def may_send(sender: str, recipients: list[str]) -> bool:
        # One for each recipient. If they do not all fit in what is left of the
        # sender's hour, none of them is counted.
        decision = await limiter.hit(f"sender:{sender}", "500/hour", cost=len(recipients))
        return decision.allowed

    # --8<-- [end:hit-cost]
    readers = [f"reader-{number}@example.com" for number in range(300)]
    assert await may_send("news", readers)
    assert not await may_send("news", readers)  # 300 more do not fit in the 200 left
    assert await may_send("news", readers[:200])  # and were not counted: 200 still do
    assert not await may_send("news", readers[:1])


@pytest.mark.anyio
async def test_each_scope_keeps_a_count_of_its_own_for_the_same_key() -> None:
    limiter = new_limiter()

    # --8<-- [start:hit-scope]
    async def may_export(user_id: int) -> bool:
        return (await limiter.hit(f"user:{user_id}", "2/hour", scope="exports")).allowed

    async def may_import(user_id: int) -> bool:
        # The same user and the same rate, counted apart: each scope is a bucket of its own.
        return (await limiter.hit(f"user:{user_id}", "2/hour", scope="imports")).allowed

    # --8<-- [end:hit-scope]
    assert [await may_export(42) for _ in range(3)] == [True, True, False]
    assert [await may_import(42) for _ in range(3)] == [True, True, False]
    unscoped = await limiter.hit("user:42", "2/hour", cost=0)
    assert unscoped.remaining == 2  # and neither was counted where there is no scope


@pytest.mark.anyio
async def test_a_forced_cost_is_counted_even_though_it_does_not_fit() -> None:
    limiter = new_limiter()

    # --8<-- [start:hit-force]
    async def record_usage(user_id: int, tokens: int) -> None:
        # The tokens are already spent, so they are counted whether or not they fit.
        await limiter.hit(f"user:{user_id}", "1000/day", cost=tokens, scope="tokens", force=True)

    # --8<-- [end:hit-force]
    await record_usage(42, 600)
    await record_usage(42, 600)  # 200 more than was left
    left = await limiter.hit("user:42", "1000/day", cost=0, scope="tokens")
    assert (left.allowed, left.remaining) == (False, 0)


def test_a_limit_told_to_skip_does_not_apply_to_a_request_its_key_cannot_name() -> None:
    limiter, app = new_limiter(), FastAPI()

    # --8<-- [start:limit-skip]
    # The gateway names the tenant on every request it lets in from outside. A
    # request with no X-Tenant came from inside, and this limit does not apply to it.
    by_tenant = limiter.limit("2/minute", key=RequestHeader("X-Tenant"), on_missing_key="skip")

    @app.get("/reports", dependencies=[Depends(by_tenant)])
    async def reports() -> dict[str, list[str]]:
        return {"reports": []}

    # --8<-- [end:limit-skip]
    with TestClient(app) as client:
        acme = {"X-Tenant": "acme"}
        named = [client.get("/reports", headers=acme).status_code for _ in range(3)]
        unnamed = [client.get("/reports") for _ in range(5)]
    assert named == [200, 200, 429]
    assert [reply.status_code for reply in unnamed] == [200] * 5
    assert "x-ratelimit-limit" not in unnamed[0].headers  # nothing was counted for them


def test_a_meter_told_to_skip_counts_nothing_for_a_caller_its_key_cannot_name() -> None:
    limiter, app = new_limiter(), FastAPI()

    # --8<-- [start:meter-skip]
    async def metered(customer: Annotated[Customer, Depends(current_customer)]) -> str | None:
        # Customers on the unlimited plan have no budget: returning None exempts them.
        return None if customer.plan == "unlimited" else f"customer:{customer.name}"

    budget = limiter.meter("1000/day", key=metered, scope="tokens", on_missing_key="skip")

    @app.post("/chat")
    async def chat(prompt: str, meter: Annotated[Meter, Depends(budget)]) -> Reply:
        reply = await ask_the_model(prompt)
        await meter.charge(reply.tokens)  # counts nothing where the key returned None
        return reply

    # --8<-- [end:meter-skip]
    def ask(key: str, times: int) -> list[int]:
        asked = [
            client.post("/chat", params={"prompt": "hello"}, headers={"X-API-Key": key})
            for _ in range(times)
        ]
        return [reply.status_code for reply in asked]

    with TestClient(app) as client:
        # 400 tokens a reply: the third leaves acme 200 over, and the fourth is turned away.
        assert ask("acme-key", 4) == [200, 200, 200, 429]
        assert ask("globex-key", 6) == [200] * 6
        assert ask("nobodys-key", 1) == [401]


@pytest.mark.anyio
async def test_a_meter_made_by_hand_counts_in_the_scope_it_is_given() -> None:
    limiter = new_limiter()

    # --8<-- [start:meter-direct]
    async def summarize_overnight(user_id: int, documents: list[str]) -> list[str]:
        # A job has no request to resolve a meter from, so it makes one. The scope
        # keeps this budget apart from what the same user spends anywhere else.
        meter = Meter(limiter, f"user:{user_id}", "1000/day", scope="batch")
        summaries: list[str] = []
        for document in documents:
            if not (await meter.hit(0)).allowed:
                break  # nothing is left of today's budget
            reply = await ask_the_model(document)
            await meter.charge(reply.tokens)
            summaries.append(reply.text)
        return summaries

    # --8<-- [end:meter-direct]
    # 400 tokens a summary: the third leaves the budget 200 over, and the job stops.
    assert await summarize_overnight(42, ["one", "two", "three", "four"]) == ["ONE", "TWO", "THREE"]
    batch = await limiter.hit("user:42", "1000/day", cost=0, scope="batch")
    unscoped = await limiter.hit("user:42", "1000/day", cost=0)
    assert (batch.allowed, batch.remaining) == (False, 0)
    assert (unscoped.allowed, unscoped.remaining) == (True, 1000)


def test_a_middleware_with_a_cost_takes_that_much_from_the_allowance_it_shares() -> None:
    limiter = new_limiter()
    api_routes, report_routes = [Route("/items", ok)], [Route("/monthly", ok)]

    # --8<-- [start:middleware-cost]
    # One allowance of 60 a minute for each caller, which both apps count against:
    # the limiter, rate, key and scope are the same. A report takes ten of it.
    api, reports = Starlette(routes=api_routes), Starlette(routes=report_routes)
    api.add_middleware(RateLimitMiddleware, limiter=limiter, rates="60/minute")
    reports.add_middleware(RateLimitMiddleware, limiter=limiter, rates="60/minute", cost=10)
    # --8<-- [end:middleware-cost]
    with TestClient(api) as light, TestClient(reports) as heavy:
        assert heavy.get("/monthly").headers["x-ratelimit-remaining"] == "50"
        assert light.get("/items").headers["x-ratelimit-remaining"] == "49"
        assert [heavy.get("/monthly").status_code for _ in range(5)] == [200] * 4 + [429]
        assert light.get("/items").headers["x-ratelimit-remaining"] == "8"


def test_a_middleware_that_counts_failures_counts_only_the_statuses_it_is_given() -> None:
    limiter = new_limiter()

    async def account(request: Request) -> JSONResponse:
        if request.headers.get("Authorization") != "Bearer ada":
            return JSONResponse({"detail": "Sign in first."}, status_code=401)
        return JSONResponse({"name": "Ada"})

    routes = [Route("/account", account)]

    # --8<-- [start:middleware-failures]
    app = Starlette(routes=routes)
    # Only a response with one of these statuses is counted, whichever route sent
    # it. After five in an hour, the caller is turned away before the app runs.
    app.add_middleware(
        RateLimitMiddleware, limiter=limiter, rates="5/hour", count="failures", failures={401, 403}
    )
    # --8<-- [end:middleware-failures]
    ada = {"Authorization": "Bearer ada"}
    with TestClient(app) as client:
        assert [client.get("/account", headers=ada).status_code for _ in range(8)] == [200] * 8
        assert [client.get("/nowhere").status_code for _ in range(8)] == [404] * 8
        assert [client.get("/account").status_code for _ in range(6)] == [401] * 5 + [429]
        assert client.get("/account", headers=ada).status_code == 429  # signed in or not


def test_endpoints_that_share_a_scope_draw_on_one_allowance_each_at_its_own_cost() -> None:
    limiter = new_limiter()

    # --8<-- [start:limited-scope-cost]
    # One allowance of sixty a minute, which both endpoints draw on. The scope is
    # what makes it one allowance, and the cost is what each endpoint takes from it.
    @limiter.limited("60/minute", scope="work")
    async def search(request: Request) -> JSONResponse:
        return JSONResponse({"results": []})

    @limiter.limited("60/minute", scope="work", cost=10)
    async def export(request: Request) -> JSONResponse:
        return JSONResponse({"export": "started"})

    # --8<-- [end:limited-scope-cost]
    app = Starlette(routes=[Route("/search", search), Route("/exports", export, methods=["POST"])])
    with TestClient(app) as client:
        assert client.post("/exports").headers["x-ratelimit-remaining"] == "50"
        assert client.get("/search").headers["x-ratelimit-remaining"] == "49"


def test_a_decorated_endpoint_told_to_skip_does_not_limit_a_caller_its_key_cannot_name() -> None:
    limiter = new_limiter()

    # --8<-- [start:limited-skip]
    # Each signed-in caller may start two exports a minute. For anyone else the
    # key returns None and the limit is skipped: the endpoint turns them away.
    @limiter.limited("2/minute", key=authenticated_user, on_missing_key="skip")
    async def export(request: Request) -> JSONResponse:
        if not request.user.is_authenticated:
            return JSONResponse({"detail": "Sign in first."}, status_code=401)
        return JSONResponse({"export": "started"})

    # --8<-- [end:limited-skip]
    app = Starlette(
        routes=[Route("/exports", export, methods=["POST"])],
        middleware=[Middleware(AuthenticationMiddleware, backend=TokenAuth())],
    )
    with TestClient(app) as client:
        ada = {"Authorization": "Bearer ada"}
        signed_in = [client.post("/exports", headers=ada).status_code for _ in range(3)]
        anonymous = [client.post("/exports") for _ in range(5)]
    assert signed_in == [200, 200, 429]
    assert [reply.status_code for reply in anonymous] == [401] * 5
    assert "x-ratelimit-limit" not in anonymous[0].headers  # nothing was counted for them


def test_ipv6_callers_are_grouped_by_as_long_a_prefix_as_the_key_is_given() -> None:
    limiter, app = new_limiter(), FastAPI()

    # --8<-- [start:ipv6-prefix]
    # Count a whole /56 as one caller, for providers that give each subscriber that much.
    caller = ClientIP(ipv6_prefix=56)
    # --8<-- [end:ipv6-prefix]

    @app.get("/search", dependencies=[Depends(limiter.limit("1/minute", key=caller))])
    async def search() -> dict[str, list[str]]:
        return {"results": []}

    def status_from(address: str) -> int:
        with TestClient(app, client=(address, 50000)) as client:
            return client.get("/search").status_code

    assert status_from("2001:db8:0:100::1") == 200
    assert status_from("2001:db8:0:1ff::2") == 429  # another /64 of the same /56
    assert status_from("2001:db8:0:200::1") == 200  # the /56 next door


def test_a_proxy_on_a_unix_socket_is_believed_about_who_is_calling_once_it_is_trusted() -> None:
    limiter, app = new_limiter(), FastAPI()

    # --8<-- [start:unix-socket]
    # nginx reaches the app through a socket file that nothing else can open, and
    # adds the address it saw to X-Forwarded-For.
    caller = ClientIP(trust_unix_socket=True)
    # --8<-- [end:unix-socket]

    @app.get("/search", dependencies=[Depends(limiter.limit("1/minute", key=caller))])
    async def search() -> dict[str, list[str]]:
        return {"results": []}

    with TestClient(over_a_unix_socket(app)) as client:
        one, other = {"X-Forwarded-For": "198.51.100.9"}, {"X-Forwarded-For": "198.51.100.10"}
        statuses = [client.get("/search", headers=who).status_code for who in (one, one, other)]
    assert statuses == [200, 429, 200]


def test_an_endpoint_that_counts_by_hand_can_raise_the_429_with_headers_of_its_choosing() -> None:
    limiter, app = new_limiter(), FastAPI()

    # --8<-- [start:raise-exceeded]
    @app.post("/documents/{document_id}/shares")
    async def share(document_id: int) -> dict[str, int]:
        # Counted against the document's owner, who is known only once it is loaded.
        decision = await limiter.hit(f"user:{OWNERS[document_id]}", "3/hour", scope="shares")
        if not decision.allowed:
            raise RateLimitExceeded(decision, headers=XRateLimitHeaders().headers(decision))
        return {"shared": document_id}

    # --8<-- [end:raise-exceeded]
    with TestClient(app) as client:
        replies = [client.post("/documents/7/shares") for _ in range(4)]
    assert [reply.status_code for reply in replies] == [200, 200, 200, 429]
    refused = replies[-1]
    assert refused.json() == {"detail": "Rate limit exceeded. Try again in 3600 seconds."}
    assert refused.headers["retry-after"] == "3600"
    assert (refused.headers["x-ratelimit-limit"], refused.headers["x-ratelimit-remaining"]) == (
        "3",
        "0",
    )


@pytest.mark.anyio
async def test_an_observer_told_to_leave_the_rate_off_keeps_one_series_whatever_the_rate() -> None:
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    # --8<-- [start:otel-rate]
    # Each customer has a rate of their own. As an attribute, the rate would give
    # the metric a series for every customer, so it is left off.
    observer = OTelObserver(meter_provider=provider, rate=False)
    limiter = Limiter(observers=[observer])
    # --8<-- [end:otel-rate]
    await limiter.hit("customer:acme", "100/minute", scope="api")
    await limiter.hit("customer:globex", "5000/minute", scope="api")
    recorded = {
        "paceapi.rate_limit.scope": "api",
        "paceapi.rate_limit.result": "allowed",
        "paceapi.rate_limit.kind": "count",
    }
    assert points(reader)[DECISIONS] == [(recorded, 2)]
