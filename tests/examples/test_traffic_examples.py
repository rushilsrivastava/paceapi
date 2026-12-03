"""The traffic features in one app: each claim the docs make about their order, run."""

import asyncio
import time
from collections.abc import Awaitable, Callable

import httpx
import pytest
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route

from paceapi import Cache, ConcurrencyLimit, Deadline, FixedWindow, Limiter, LoadShedder
from paceapi.integrations.starlette import CoalescingMiddleware, ResponseCacheMiddleware
from paceapi.testing import FrozenClock
from tests.examples.test_examples import load
from tests.integrations.responses import Watching

PAID, FREE = {"X-API-Key": "key-paid"}, {"X-API-Key": "key-free"}


class Site:
    """The example app, with what it was made of to hand."""

    def __init__(
        self,
        *,
        busy: ConcurrencyLimit | None = None,
        deadline: Deadline | None = None,
        shedder: LoadShedder | None = None,
        rate: str = "100/minute",
    ) -> None:
        module = load("traffic_together")
        self.db = module.Warehouse()
        self.busy = busy or ConcurrencyLimit(100)
        self.shedder = shedder or LoadShedder({"anonymous": 0.5}, max_in_flight=1000)
        self.app = module.create_app(
            shedder=self.shedder,
            deadline=deadline or Deadline(30),
            limiter=Limiter(clock=FrozenClock(), algorithm=FixedWindow()),
            busy=self.busy,
            db=self.db,
            rate=rate,
        )

    def run[T](self, scene: Callable[[httpx.AsyncClient], Awaitable[T]]) -> T:
        async def played() -> T:
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                return await scene(client)

        return asyncio.run(played())


def test_requests_answered_by_another_take_no_place_and_are_all_counted() -> None:
    # One place, and nobody waits for it: five requests for one report would be four
    # 503s if each had to take it. And a rate that five requests use up.
    site = Site(busy=ConcurrencyLimit(1), rate="5/minute")

    async def a_crowd(client: httpx.AsyncClient) -> list[httpx.Response]:
        crowd = [asyncio.create_task(client.get("/reports/2026-11")) for _ in range(5)]
        await asyncio.sleep(0.02)
        site.db.answer.set()
        return [*[await each for each in crowd], await client.get("/reports/2026-11")]

    *crowd, one_more = site.run(a_crowd)
    assert [reply.status_code for reply in crowd] == [200] * 5
    assert site.db.asked == ["2026-11"]  # one of the five reached the app
    assert one_more.status_code == 429  # and all five were counted by the limit


def test_callers_with_different_api_keys_are_not_answered_by_one_another() -> None:
    # The example tells its callers apart by X-API-Key, which coalescing has to be told.
    site = Site()

    async def two_callers(client: httpx.AsyncClient) -> list[httpx.Response]:
        asks = [
            asyncio.create_task(client.get("/reports/2026-11", headers={"x-api-key": key}))
            for key in ("key-paid", "key-free")
        ]
        await asyncio.sleep(0.02)
        site.db.answer.set()
        return [await each for each in asks]

    replies = site.run(two_callers)
    assert [reply.status_code for reply in replies] == [200, 200]
    assert site.db.asked == ["2026-11", "2026-11"]  # each reached the app


def test_the_wait_for_a_place_counts_toward_the_deadline() -> None:
    site = Site(busy=ConcurrencyLimit(1, wait=30), deadline=Deadline(0.05))

    async def a_report(client: httpx.AsyncClient) -> tuple[httpx.Response, int]:
        # The one place is held for the whole of this, by nobody the deadline can stop:
        # the request can only be waiting for it when its time runs out.
        held = await site.busy.acquire()
        assert held is not None
        try:
            report = await asyncio.wait_for(client.get("/reports/2026-11"), 5)
            return report, site.busy.in_flight
        finally:
            held.release()

    began = time.monotonic()
    report, in_flight = site.run(a_report)
    late = {"detail": "The request took longer than its deadline of 0.05 seconds."}
    # Not a 503 half a minute on: its time ran while it waited, and ran out.
    assert (report.status_code, report.json()) == (504, late)
    assert time.monotonic() - began < 5
    assert in_flight == 1  # the place was still held when it was answered
    assert site.db.asked == []  # and it was the wait that was stopped, not the endpoint
    assert site.busy.in_flight == 0
    assert site.shedder.in_flight == 0


def test_a_request_that_is_turned_away_is_not_counted_by_the_limit() -> None:
    # At half of what the process can do, the anonymous are turned away. A rate of two.
    site = Site(shedder=LoadShedder({"anonymous": 0.5}, max_in_flight=2), rate="2/minute")

    async def a_busy_moment(client: httpx.AsyncClient) -> list[httpx.Response]:
        paying = asyncio.create_task(client.get("/reports/2026-10", headers=PAID))
        await asyncio.sleep(0.01)
        anonymous = await client.get("/reports/2026-11")
        also_paying = asyncio.create_task(client.get("/reports/2026-12", headers=PAID))
        await asyncio.sleep(0.01)
        site.db.answer.set()
        return [anonymous, await paying, await also_paying]

    anonymous, paying, also_paying = site.run(a_busy_moment)
    assert anonymous.status_code == 503
    assert anonymous.json() == {"detail": "The server is busy. Try again in 1 second."}
    # Had the one turned away been counted, the rate of two would be used up by now.
    assert (paying.status_code, also_paying.status_code) == (200, 200)
    assert site.db.asked == ["2026-10", "2026-12"]


@pytest.mark.parametrize(
    ("coalescing_outside", "misses_and_writes"), [(True, (1, 1)), (False, (10, 10))]
)
def test_a_response_cache_goes_just_inside_coalescing(
    *, coalescing_outside: bool, misses_and_writes: tuple[int, int]
) -> None:
    watching, calls, answer = Watching(), 0, asyncio.Event()
    pages = Cache(ttl=60, observers=[watching]).namespace("pages")

    async def page(request: Request) -> Response:
        nonlocal calls
        calls += 1
        await answer.wait()
        return PlainTextResponse("made")

    kept = Middleware(ResponseCacheMiddleware, namespace=pages, resource="public")
    together = Middleware(CoalescingMiddleware)
    # The first in this list is the outermost.
    order = [together, kept] if coalescing_outside else [kept, together]
    app = Starlette(routes=[Route("/", page)], middleware=order)

    async def a_crowd() -> list[httpx.Response]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            crowd = [asyncio.create_task(client.get("/")) for _ in range(10)]
            await asyncio.sleep(0.02)
            answer.set()
            return [await each for each in crowd]

    replies = asyncio.run(a_crowd())
    assert [(reply.status_code, reply.text) for reply in replies] == [(200, "made")] * 10
    assert calls == 1  # the app is asked once either way
    # What differs is the store: one read and one write, or one of each for everyone.
    assert (watching.told.count("miss"), watching.told.count("set")) == misses_and_writes


def test_a_health_check_is_answered_whatever_the_app_is_doing() -> None:
    # A balancer that is told 503, or 429, takes the instance out just when the others
    # need it most. Here the anonymous are being shed, every place is held, and the
    # balancer asks more often than the rate allows one address.
    module = load("traffic_health_check")
    busy = ConcurrencyLimit(2)
    shedder = LoadShedder({"anonymous": 0.5}, max_in_flight=4)
    app = module.create_app(
        shedder=shedder,
        deadline=Deadline(30),
        limiter=Limiter(clock=FrozenClock(), algorithm=FixedWindow()),
        busy=busy,
        rate="5/minute",
    )

    async def scene(client: httpx.AsyncClient) -> tuple[list[int], list[int]]:
        held = [await busy.acquire("everyone") for _ in range(2)]
        at_work = [shedder.admit("paid") for _ in range(3)]
        checks = [(await client.get("/healthz")).status_code for _ in range(8)]
        # A paying customer is never shed: what turns these away is that no place is free.
        others = [
            (await client.get("/reports/2026-11", headers=PAID)).status_code for _ in range(2)
        ]
        for place in (*held, *at_work):
            assert place is not None
            place.release()
        return checks, others

    async def played() -> tuple[list[int], list[int]]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await scene(client)

    checks, others = asyncio.run(played())
    assert checks == [200] * 8
    assert others == [503, 503]  # everything else still needs a place, and there is none
