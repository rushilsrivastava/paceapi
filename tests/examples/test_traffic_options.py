"""Options of the traffic features, as the docs show them: each is set here and seen to act.

The marked sections are included in the pages under docs/learn/traffic/. Every test
fails if the option it shows is left out, or left at its default.
"""

import asyncio
from dataclasses import dataclass
from typing import Annotated

import pytest
from fastapi import Depends, FastAPI, Header
from starlette.authentication import AuthCredentials, AuthenticationBackend, BaseUser, SimpleUser
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.requests import HTTPConnection, Request
from starlette.responses import PlainTextResponse

from paceapi import (
    ConcurrencyLimit,
    ConcurrencyLimitExceeded,
    Deadline,
    DeadlineExceeded,
    LoadShedder,
    Overloaded,
)
from paceapi.integrations.starlette import CoalescingMiddleware, LoadSheddingMiddleware
from tests.integrations.test_held_places import asking, until

REPORT = "/reports/2026-11"
PLANS = {"key-paid": "paid", "key-free": "free"}  # a stand-in for your API keys


@dataclass(frozen=True)
class Settings:
    """A stand-in for an app's configuration, here with every traffic feature switched off."""

    concurrency_limits_on: bool = False
    deadlines_on: bool = False
    shedding_on: bool = False
    report_seconds: float = 0.02


settings = Settings()


class Warehouse:
    """A stand-in for a slow service: it notes what it is asked, and answers when told to."""

    def __init__(self) -> None:
        self.answer = asyncio.Event()
        self.asked: list[str] = []

    async def report(self, month: str) -> dict[str, object]:
        self.asked.append(month)
        await self.answer.wait()
        return {"month": month, "orders": 1200}

    async def orders_of(self, user: str | None) -> list[str]:
        self.asked.append(user or "nobody")
        await self.answer.wait()
        return ["order-1", "order-2"]


def signed_in(authorization: Annotated[str | None, Header()] = None) -> str | None:
    """A stand-in for your authentication: `Authorization: Bearer <name>`, or nobody."""
    scheme, _, name = (authorization or "").partition(" ")
    return name if scheme == "Bearer" and name else None


def current_plan(x_api_key: Annotated[str | None, Header()] = None) -> str:
    """A stand-in for whatever looks up a caller's plan once FastAPI has the request."""
    return PLANS.get(x_api_key or "", "anonymous")


def by_plan(connection: HTTPConnection) -> str | None:
    """The same, read from the connection alone, as `LoadSheddingMiddleware` needs it."""
    return PLANS.get(connection.headers.get("x-api-key", ""), "anonymous")


# --8<-- [start:coalescing-user]
class Account(SimpleUser):
    """A user that says what identifies it, which Starlette's `SimpleUser` does not."""

    @property
    def identity(self) -> str:
        return self.username


class NamedByTheGateway(AuthenticationBackend):
    """A stand-in for your authentication: here a gateway names the user in `X-User`."""

    async def authenticate(self, conn: HTTPConnection) -> tuple[AuthCredentials, BaseUser] | None:
        name = conn.headers.get("x-user")
        return (AuthCredentials(["authenticated"]), Account(name)) if name else None


# --8<-- [end:coalescing-user]


@pytest.mark.anyio
async def test_a_concurrency_limit_that_is_switched_off_holds_nobody_back() -> None:
    db, app = Warehouse(), FastAPI()
    # --8<-- [start:concurrency-enabled]
    reports = ConcurrencyLimit(10, enabled=settings.concurrency_limits_on)
    # --8<-- [end:concurrency-enabled]

    @app.get("/reports/{month}")
    @reports.held()
    async def report(month: str) -> dict[str, object]:
        return await db.report(month)

    crowd = asyncio.create_task(asking(app, *[REPORT] * 11))
    await until(lambda: len(db.asked) == 11)  # one more than there are places for
    assert reports.in_flight == 0  # and nothing is counted
    db.answer.set()
    assert [reply.status_code for reply in await crowd] == [200] * 11


@pytest.mark.anyio
async def test_a_request_whose_key_names_nobody_is_let_by_with_no_place_taken() -> None:
    db, app = Warehouse(), FastAPI()
    exports = ConcurrencyLimit(1)

    # --8<-- [start:held-skip]
    # One pool of slots per signed-in user. A request with no user takes no slot.
    @app.get("/export")
    @exports.held(key="user", on_missing_key="skip")
    async def export(user: Annotated[str | None, Depends(signed_in)]) -> list[str]:
        return await db.orders_of(user)

    # --8<-- [end:held-skip]

    anonymous = asyncio.create_task(asking(app, "/export", "/export", "/export"))
    await until(lambda: db.asked == ["nobody"] * 3)  # three at once, past a limit of one
    assert exports.in_flight == 0
    ada = {"Authorization": "Bearer ada"}
    first = asyncio.create_task(asking(app, "/export", **ada))
    await until(lambda: exports.in_flight == 1)
    (second,) = await asking(app, "/export", **ada)
    assert second.status_code == 503  # a user is still held to the limit
    db.answer.set()
    assert [reply.status_code for reply in [*await anonymous, *await first]] == [200] * 4
    assert exports.in_flight == 0


@pytest.mark.anyio
async def test_a_deadline_that_is_switched_off_stops_nothing() -> None:
    db, app = Warehouse(), FastAPI()
    # --8<-- [start:deadline-enabled]
    reports = Deadline(settings.report_seconds, enabled=settings.deadlines_on)
    # --8<-- [end:deadline-enabled]

    @app.get("/reports/{month}")
    @reports.enforced()
    async def report(month: str) -> dict[str, object]:
        return await db.report(month)

    asked = asyncio.create_task(asking(app, REPORT))
    await asyncio.sleep(reports.seconds * 3)  # well past its time
    db.answer.set()
    (reply,) = await asked
    assert (reply.status_code, reply.json()) == (200, {"month": "2026-11", "orders": 1200})


@pytest.mark.anyio
async def test_a_request_that_is_shed_is_told_to_wait_as_long_as_the_shedder_says() -> None:
    app = FastAPI()
    # --8<-- [start:shed-retry-after]
    shedder = LoadShedder({"anonymous": 0.5, "free": 0.8}, max_in_flight=200, retry_after=5)
    # --8<-- [end:shed-retry-after]
    app.add_middleware(LoadSheddingMiddleware, shedder=shedder, priority=by_plan)

    @app.get("/menu")
    async def menu() -> str:
        return "served"

    for _ in range(100):
        shedder.admit("paid")
    assert shedder.load == 0.5  # where the anonymous are turned away
    (shed,) = await asking(app, "/menu")
    assert shed.status_code == 503
    assert shed.headers["retry-after"] == "5"
    assert shed.json() == {"detail": "The server is busy. Try again in 5 seconds."}


def test_a_shedder_that_is_switched_off_turns_nobody_away() -> None:
    # --8<-- [start:shed-enabled]
    shedder = LoadShedder({"anonymous": 0.5}, max_in_flight=200, enabled=settings.shedding_on)
    # --8<-- [end:shed-enabled]
    places = [shedder.admit("anonymous") for _ in range(201)]
    assert None not in places  # more than the process can do, and all were admitted
    assert shedder.in_flight == 0  # and nothing is counted


@pytest.mark.anyio
async def test_a_slot_taken_by_hand_is_refused_with_headers_of_the_apps_own() -> None:
    db, app = Warehouse(), FastAPI()
    reports = ConcurrencyLimit(1)

    # --8<-- [start:concurrency-exceeded]
    @app.get("/reports/{month}")
    async def report(month: str) -> dict[str, object]:
        slot = await reports.acquire()
        if slot is None:
            # The same 503 and Retry-After as @reports.held(), plus an extra header.
            raise ConcurrencyLimitExceeded(reports, headers={"X-Limited-By": "reports"})
        try:
            return await db.report(month)
        finally:
            slot.release()

    # --8<-- [end:concurrency-exceeded]

    first = asyncio.create_task(asking(app, REPORT))
    await until(lambda: reports.in_flight == 1)
    (busy,) = await asking(app, "/reports/2026-12")
    assert busy.status_code == 503
    assert busy.headers["x-limited-by"] == "reports"
    assert busy.headers["retry-after"] == "1"
    assert busy.json() == {"detail": "Too many requests in flight. Try again in 1 second."}
    db.answer.set()
    assert [reply.status_code for reply in await first] == [200]
    assert reports.in_flight == 0


@pytest.mark.anyio
async def test_a_deadline_kept_by_hand_is_answered_with_headers_of_the_apps_own() -> None:
    db, app = Warehouse(), FastAPI()
    upstream = Deadline(0.01)

    # --8<-- [start:deadline-exceeded]
    @app.get("/reports/{month}")
    async def report(month: str) -> dict[str, object]:
        try:
            async with asyncio.timeout(upstream.seconds):
                return await db.report(month)
        except TimeoutError:
            # The same 504 as @upstream.enforced(), plus an extra header.
            raise DeadlineExceeded(upstream, headers={"Retry-After": "30"}) from None

    # --8<-- [end:deadline-exceeded]

    (late,) = await asking(app, REPORT)
    assert late.status_code == 504
    assert late.headers["retry-after"] == "30"
    assert late.json() == {"detail": "The request took longer than its deadline of 0.01 seconds."}


@pytest.mark.anyio
async def test_a_request_shed_by_hand_is_answered_with_headers_of_the_apps_own() -> None:
    db, app = Warehouse(), FastAPI()
    shedder = LoadShedder({"free": 0.5}, max_in_flight=2)

    # --8<-- [start:overloaded]
    @app.get("/reports/{month}")
    async def report(month: str, plan: Annotated[str, Depends(current_plan)]) -> dict[str, object]:
        slot = shedder.admit(plan)
        if slot is None:
            # The same 503 and Retry-After as LoadSheddingMiddleware, plus an extra header.
            raise Overloaded(shedder, headers={"X-Shed-Priority": plan})
        try:
            return await db.report(month)
        finally:
            slot.release()

    # --8<-- [end:overloaded]

    free = {"X-API-Key": "key-free"}
    held = shedder.admit("paid")  # half of what the process can do
    assert held is not None
    (shed,) = await asking(app, REPORT, **free)
    assert shed.status_code == 503
    assert shed.headers["x-shed-priority"] == "free"
    assert shed.headers["retry-after"] == "1"
    assert shed.json() == {"detail": "The server is busy. Try again in 1 second."}
    held.release()
    db.answer.set()
    assert [reply.status_code for reply in await asking(app, REPORT, **free)] == [200]
    assert shedder.in_flight == 0


@pytest.mark.anyio
async def test_requests_that_differ_in_a_header_named_in_vary_are_each_answered() -> None:
    db, app = Warehouse(), FastAPI()
    # --8<-- [start:coalescing-vary]
    # Reports are translated: a request is only answered with a response in its language.
    app.add_middleware(CoalescingMiddleware, vary=["Accept-Language"])
    # --8<-- [end:coalescing-vary]

    @app.get("/reports/{month}")
    async def report(month: str, accept_language: Annotated[str, Header()]) -> dict[str, object]:
        return {**await db.report(month), "language": accept_language}

    french = asyncio.create_task(asking(app, REPORT, REPORT, **{"Accept-Language": "fr"}))
    await until(lambda: len(db.asked) == 1)
    english = asyncio.create_task(asking(app, REPORT, **{"Accept-Language": "en"}))
    await until(lambda: len(db.asked) == 2)  # not left to wait for the French one
    await asyncio.sleep(0.01)
    assert len(db.asked) == 2  # the two who asked in French are answered by one
    db.answer.set()
    replies = [*await french, *await english]
    assert [reply.json()["language"] for reply in replies] == ["fr", "fr", "en"]


@pytest.mark.anyio
async def test_callers_told_apart_by_a_header_named_in_credentials_are_each_answered() -> None:
    db, app = Warehouse(), FastAPI()
    # --8<-- [start:coalescing-credentials]
    # Callers are identified by X-API-Key here. The list replaces the default, so
    # Authorization and Cookie are listed again.
    app.add_middleware(CoalescingMiddleware, credentials=["Authorization", "Cookie", "X-API-Key"])
    # --8<-- [end:coalescing-credentials]

    @app.get("/reports/{month}")
    async def report(month: str) -> dict[str, object]:
        return await db.report(month)

    paid = asyncio.create_task(asking(app, REPORT, REPORT, **{"X-API-Key": "key-paid"}))
    await until(lambda: len(db.asked) == 1)
    free = asyncio.create_task(asking(app, REPORT, **{"X-API-Key": "key-free"}))
    await until(lambda: len(db.asked) == 2)  # not left to wait for the paying caller's
    ada = asyncio.create_task(asking(app, REPORT, Authorization="Bearer ada"))
    await until(lambda: len(db.asked) == 3)  # the headers listed again still count
    await asyncio.sleep(0.01)
    assert len(db.asked) == 3  # one caller's own two requests are answered by one
    db.answer.set()
    replies = [*await paid, *await free, *await ada]
    assert [reply.status_code for reply in replies] == [200] * 4


@pytest.mark.anyio
async def test_two_users_behind_one_gateway_token_are_each_answered() -> None:
    db, app = Warehouse(), FastAPI()
    # --8<-- [start:coalescing-authentication]
    # The middleware added last runs first. Authentication is added after coalescing,
    # so a request's user is known when it is matched, and is part of the match.
    app.add_middleware(CoalescingMiddleware)
    app.add_middleware(AuthenticationMiddleware, backend=NamedByTheGateway())
    # --8<-- [end:coalescing-authentication]

    @app.get("/orders")
    async def orders(request: Request) -> list[str]:
        return await db.orders_of(request.user.identity)

    gateway = {"Authorization": "Bearer the-gateway"}  # the same for every user
    ada = asyncio.create_task(asking(app, "/orders", "/orders", **gateway, **{"X-User": "ada"}))
    await until(lambda: len(db.asked) == 1)
    grace = asyncio.create_task(asking(app, "/orders", **gateway, **{"X-User": "grace"}))
    await until(lambda: len(db.asked) == 2)  # not left to wait for what is ada's
    await asyncio.sleep(0.01)
    assert db.asked == ["ada", "grace"]  # ada's own two requests are answered by one
    db.answer.set()
    replies = [*await ada, *await grace]
    assert [reply.status_code for reply in replies] == [200] * 3


@pytest.mark.parametrize(("length", "reached"), [(64 * 1024, 1), (64 * 1024 + 1, 2)])
@pytest.mark.anyio
async def test_a_response_longer_than_max_body_is_made_for_each_caller(
    length: int, reached: int
) -> None:
    db, app = Warehouse(), FastAPI()
    # --8<-- [start:coalescing-max-body]
    # Share responses of up to 64 KiB. A longer one is not buffered: every caller that
    # waited for it asks the app itself.
    app.add_middleware(CoalescingMiddleware, max_body=64 * 1024)
    # --8<-- [end:coalescing-max-body]

    @app.get("/exports/{month}")
    async def export(month: str) -> PlainTextResponse:
        await db.report(month)
        return PlainTextResponse("x" * length)

    both = asyncio.create_task(asking(app, "/exports/2026-11", "/exports/2026-11"))
    await until(lambda: len(db.asked) == 1)
    await asyncio.sleep(0.01)
    assert len(db.asked) == 1  # the second waits to learn whether the first can be shared
    db.answer.set()
    assert [len(reply.content) for reply in await both] == [length, length]
    assert len(db.asked) == reached
