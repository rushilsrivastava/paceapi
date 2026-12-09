"""Options of the cache, as the docs show them: each is set here and seen to act.

The marked sections are included in the pages under docs/learn/caching/. Every test
fails if the option it shows is left out, or left at its default.
"""

import asyncio
import logging
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from functools import partial
from typing import Annotated

import pytest
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.security import APIKeyHeader
from fastapi.testclient import TestClient
from pydantic import BaseModel
from starlette.authentication import AuthCredentials, AuthenticationBackend, BaseUser, SimpleUser
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.requests import HTTPConnection
from starlette.responses import PlainTextResponse

from paceapi import Cache, MemoryStore, PickleSerializer, RequestHeader
from paceapi.integrations.starlette import ResponseCacheMiddleware
from paceapi.observe import CacheErrorEvent, CacheEvent
from paceapi.testing import FrozenClock
from tests.cache.test_events import Failing
from tests.cache.test_lock import Inside, dies_holding_the_lock
from tests.integrations.responses import ADA, BYPASSED, GRACE, CurrentUser

logger = logging.getLogger("myapp.cache")

HIT = "paceapi; hit"
CUSTOMERS = {"acme-key": "acme", "globex-key": "globex"}  # a stand-in for your API keys
COUNTRIES = {"203.0.113.5": "NZ", "198.51.100.7": "PT"}  # a stand-in for a GeoIP database


@dataclass(frozen=True)
class Settings:
    """A stand-in for an app's configuration, here with caching switched off."""

    cache_on: bool = False


settings = Settings()


class Order(BaseModel):
    id: int
    total: Decimal


class Invoice(BaseModel):
    customer_id: str
    total: Decimal


class Article(BaseModel):
    id: int
    title: str


class SearchQuery(BaseModel):
    text: str
    tags: list[str] = []


@dataclass(frozen=True)
class Quote:
    """What a supplier answers with: a price, and how many seconds it holds for."""

    price: int
    valid_for: int


class Billing:
    """A stand-in for a vendor's client, whose methods do not say what they return."""

    def __init__(self) -> None:
        self.fetched: list[str] = []

    async def fetch_invoice(self, customer_id: str) -> object:
        self.fetched.append(customer_id)
        return Invoice(customer_id=customer_id, total=Decimal("19.99"))


class Database:
    """A stand-in for your database, which notes each time it is read."""

    def __init__(self) -> None:
        self.reads: list[str] = []

    async def profile_of(self, user_id: int) -> dict[str, str]:
        self.reads.append(f"profile of {user_id}")
        return {"name": f"User {user_id}"}

    async def unread_count(self, user_id: int) -> int:
        self.reads.append(f"unread of {user_id}")
        return 3

    async def rate_of(self, currency: str) -> str:
        self.reads.append(f"rate of {currency}")
        return "0.92"

    async def products(self) -> list[str]:
        self.reads.append("products")
        return ["tea", "cups"]

    async def product(self, product_id: int) -> str:
        self.reads.append(f"product {product_id}")
        return "tea"

    async def stock_of(self, product_id: int) -> dict[str, int]:
        self.reads.append(f"stock of {product_id}")
        return {"in_stock": 40}

    async def article(self, article_id: int) -> Article:
        self.reads.append(f"article {article_id}")
        return Article(id=article_id, title="Tea")

    async def shipping_options(self, country: str) -> list[str]:
        self.reads.append(f"shipping to {country}")
        return ["courier", "post"] if country == "NZ" else ["post"]

    async def search(self, text: str, tags: list[str]) -> list[str]:
        self.reads.append(f"search for {text}")
        return [f"{tag} {text}" for tag in sorted(tags)]

    async def usage_of(self, customer: str) -> dict[str, str]:
        self.reads.append(f"usage of {customer}")
        return {"customer": customer, "plan": "metered"}

    async def prices_for(self, customer: str | None) -> dict[str, int]:
        self.reads.append(f"prices for {customer or 'anyone'}")
        return {"tea": 4 if customer is None else 3}

    async def welcome_in(self, language: str) -> str:
        self.reads.append(f"welcome in {language}")
        return {"fr": "Bienvenue"}.get(language, "Welcome")


def current_customer(x_api_key: Annotated[str | None, Header()] = None) -> str:
    """A stand-in for your authentication: the customer an API key belongs to."""
    customer = CUSTOMERS.get(x_api_key or "")
    if customer is None:
        raise HTTPException(401, "Unknown API key")
    return customer


def country_of(request: Request) -> str:
    """A stand-in for a GeoIP lookup of the address a request came from."""
    return COUNTRIES.get(request.client.host if request.client else "", "US")


@pytest.mark.anyio
async def test_a_ttl_on_get_or_set_comes_before_the_namespaces() -> None:
    clock, db = FrozenClock(), Database()
    cache = Cache(clock=clock)
    # --8<-- [start:get-or-set-ttl]
    users = cache.namespace("user", ttl=600)

    async def unread_count(user_id: int) -> int:
        # The unread count changes faster than the rest of the namespace, so this call
        # passes a TTL of its own: 30s instead of the namespace's 10 minutes.
        return await users.entity(user_id).get_or_set(
            "unread", lambda: db.unread_count(user_id), ttl=30, type=int
        )

    # --8<-- [end:get-or-set-ttl]
    assert await unread_count(1) == 3
    clock.advance(29)
    assert await unread_count(1) == 3
    assert db.reads == ["unread of 1"]  # still cached, a second short of its 30
    clock.advance(1)
    assert await unread_count(1) == 3
    assert db.reads == ["unread of 1"] * 2  # loaded again, long before the namespace's 600


@pytest.mark.anyio
async def test_a_ttl_on_set_comes_before_the_namespaces() -> None:
    clock = FrozenClock()
    cache = Cache(clock=clock)
    # --8<-- [start:set-ttl]
    quotes = cache.namespace("quote", ttl=600)

    async def remember(product_id: int, quote: Quote) -> None:
        # The supplier says how long its quote holds, so the price is cached for exactly
        # that long instead of the namespace's 10 minutes.
        await quotes.entity(product_id).set("price", quote.price, ttl=quote.valid_for)

    # --8<-- [end:set-ttl]
    await remember(7, Quote(price=1999, valid_for=3600))
    clock.advance(3599)
    assert await quotes.entity(7).get("price") == 1999  # long after the namespace's 600
    clock.advance(1)
    assert await quotes.entity(7).get("price") is None


@pytest.mark.anyio
async def test_a_value_set_with_a_type_is_found_by_a_get_with_the_same_type() -> None:
    users = Cache().namespace("user", ttl=300)
    placed = [Order(id=10, total=Decimal("19.99"))]
    await users.entity(1).set("orders", placed, type=list[Order])

    # --8<-- [start:get-type]
    async def cached_orders(user_id: int) -> list[Order] | None:
        # Read with the type the orders were set with: they come back as `Order` models.
        # Read with another type, or with none, they are a miss.
        return await users.entity(user_id).get("orders", type=list[Order])

    # --8<-- [end:get-type]
    assert await cached_orders(1) == placed
    assert await cached_orders(2) is None
    assert await users.entity(1).get("orders") is None  # asked for as plain JSON: a miss


@pytest.mark.anyio
async def test_a_cache_given_a_serializer_keeps_every_namespaces_values_with_it() -> None:
    # --8<-- [start:serializer]
    # The default serializer for every namespace of this cache. Pickle stores sets, tuples
    # and class instances as they are: only use it with a store that nothing untrusted
    # can write to.
    cache = Cache(serializer=PickleSerializer())
    permissions = cache.namespace("permissions", ttl=300)
    # --8<-- [end:serializer]
    granted = {("orders", "read"), ("orders", "refund")}
    await permissions.entity(42).set("granted", granted)
    assert await permissions.entity(42).get("granted") == granted  # a set of tuples, as it was
    with pytest.raises(TypeError, match="cannot be kept as JSON"):
        await Cache(ttl=300).namespace("permissions").entity(42).set("granted", granted)


@pytest.mark.anyio
async def test_an_observer_is_told_what_a_cache_did_and_when_its_store_failed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store, db = Failing(), Database()  # a memory store that can be made to fail

    # --8<-- [start:observers]
    class CacheStats:
        """Counts cache outcomes per namespace and logs store failures."""

        def __init__(self) -> None:
            self.outcomes: Counter[tuple[str | None, str]] = Counter()

        def on_cache(self, event: CacheEvent) -> None:
            # Counted per namespace, not per entity: one counter per user would not scale.
            self.outcomes[event.namespace, event.outcome] += 1

        def on_cache_error(self, event: CacheErrorEvent) -> None:
            # `source` is what failed: the store, a serializer or a cached function.
            logger.error(
                "Cache %s failed on %s in %s: %r",
                event.source,
                event.operation,
                event.namespace,
                event.error,
            )

    stats = CacheStats()
    cache = Cache(store, observers=[stats])
    # --8<-- [end:observers]
    profile = cache.namespace("user", ttl=600).entity(1)
    await profile.get_or_set("profile", lambda: db.profile_of(1))
    await profile.get_or_set("profile", lambda: db.profile_of(1))
    assert stats.outcomes == {("user", "miss"): 1, ("user", "set"): 1, ("user", "hit"): 1}
    store.broken.add("read")
    with caplog.at_level(logging.ERROR, logger="myapp.cache"):
        await profile.get_or_set("profile", lambda: db.profile_of(1))  # loaded all the same
    said = [record.getMessage() for record in caplog.records if record.name == "myapp.cache"]
    assert said == ["Cache store failed on get in user: ConnectionError('the store cannot read')"]


@pytest.mark.anyio
async def test_a_cache_that_is_switched_off_loads_every_value_until_it_is_switched_on() -> None:
    db = Database()
    # --8<-- [start:enabled]
    cache = Cache(enabled=settings.cache_on)
    # --8<-- [end:enabled]
    users = cache.namespace("user", ttl=600)
    for _ in range(3):
        assert await users.entity(1).get_or_set("profile", lambda: db.profile_of(1))
    assert db.reads == ["profile of 1"] * 3  # loaded every time: nothing was cached
    cache.enabled = True
    for _ in range(3):
        assert await users.entity(1).get_or_set("profile", lambda: db.profile_of(1))
    assert db.reads == ["profile of 1"] * 4


@pytest.mark.anyio
async def test_a_cached_function_given_a_type_keeps_what_its_annotation_does_not_say() -> None:
    billing = Billing()
    invoices = Cache().namespace("invoice", ttl=300)
    # --8<-- [start:cached-type]
    # The vendor's client does not annotate what `fetch_invoice` returns. `type=` declares
    # it, so results are cached and returned as `Invoice` models. Without it they would
    # be treated as plain JSON, which cannot store a model.
    fetch_invoice = invoices.cached("latest", entity="customer_id", type=Invoice)(
        billing.fetch_invoice
    )
    # --8<-- [end:cached-type]
    expected = Invoice(customer_id="acme", total=Decimal("19.99"))
    assert await fetch_invoice("acme") == expected
    assert await fetch_invoice("acme") == expected  # a model again, its total a Decimal
    assert billing.fetched == ["acme"]
    untyped = invoices.cached("untyped", entity="customer_id")(billing.fetch_invoice)
    with pytest.raises(TypeError, match="cannot be kept as JSON"):
        await untyped("acme")


@pytest.mark.anyio
async def test_a_value_made_under_the_lock_is_made_once_between_two_workers() -> None:
    store = MemoryStore()  # which stands in for the Redis both workers share
    built: list[str] = []

    async def build_report(month: str) -> dict[str, int]:
        built.append(month)
        await asyncio.sleep(0.05)  # a stand-in for a query that takes many seconds
        return {"orders": 1200, "refunds": 14}

    def worker() -> Callable[[str], Awaitable[dict[str, int]]]:
        reports = Cache(store).namespace("report", ttl=3600)

        # --8<-- [start:get-or-set-lock]
        async def monthly_report(month: str) -> dict[str, int]:
            # On a miss, one worker takes the store's lock and builds the report. The
            # others wait for it to appear, for up to the cache's `lock_wait`.
            return await reports.get_or_set(
                month, lambda: build_report(month), type=dict[str, int], lock=True
            )

        # --8<-- [end:get-or-set-lock]
        return monthly_report

    one, other = worker(), worker()
    reports = await asyncio.gather(one("2026-11"), other("2026-11"))
    assert list(reports) == [{"orders": 1200, "refunds": 14}] * 2
    assert built == ["2026-11"]  # once, where each worker would have built its own


@pytest.mark.anyio
async def test_a_cache_holds_a_lock_and_waits_for_one_only_as_long_as_it_is_told() -> None:
    store = Inside()  # a memory store that stands in for Redis, and notes each lock asked for
    # --8<-- [start:lock-times]
    # Values in this cache compute in well under a second, so both times are set below
    # their defaults of 30s and 5s: a lock whose holder crashed expires after 2s, and a
    # worker waits 0.5s for another worker's value before computing its own.
    cache = Cache(store, lock_ttl=2, lock_wait=0.5)
    # --8<-- [end:lock-times]
    prices = cache.namespace("price", ttl=60)

    async def price() -> int:
        return 4

    await dies_holding_the_lock(store, lambda make: prices.get_or_set("tea", make, lock=True))
    began = time.perf_counter()
    assert await prices.get_or_set("tea", price, lock=True) == 4
    waited = time.perf_counter() - began
    assert 0.4 < waited < 1.5  # for the half second, and not for the 2 the lock had left
    assert {held_for for _, held_for in store.asked} == {2.0}


@pytest.mark.anyio
async def test_jitter_spreads_the_expiry_of_values_that_were_loaded_together() -> None:
    store, db = MemoryStore(), Database()  # the store stands in for the Redis workers share
    # --8<-- [start:jitter]
    # Each loaded value is cached for a random 90-100% of its TTL, so values loaded at
    # the same moment do not all expire, and reload, at the same moment.
    cache = Cache(store, jitter=0.1)
    users = cache.namespace("user", ttl=600)
    # Every rate is loaded when the app starts. This namespace overrides the cache's
    # jitter to spread them further: each is cached for 50-100% of the hour.
    rates = cache.namespace("rate", ttl=3600, jitter=0.5)
    # --8<-- [end:jitter]
    # Another worker reads the same store, by a clock that is the test's to move.
    loaded = time.time()
    clock = FrozenClock(start=loaded)
    later = Cache(store, clock=clock)
    for number in range(50):
        await users.entity(number).get_or_set("profile", partial(db.profile_of, number))
        await rates.get_or_set(f"currency-{number}", partial(db.rate_of, f"currency-{number}"))

    async def cached(after: float) -> tuple[int, int]:
        """How many profiles and rates are still cached this long after they were loaded."""
        clock.advance(loaded + after - clock.now())
        profiles = [await later.namespace("user").entity(n).get("profile") for n in range(50)]
        quoted = [await later.namespace("rate").get(f"currency-{n}") for n in range(50)]
        return 50 - profiles.count(None), 50 - quoted.count(None)

    assert await cached(539) == (50, 50)  # nothing is cached for less than 90% of its TTL
    profiles, _ = await cached(570)
    assert 0 < profiles < 50  # some have expired and some have not
    assert await cached(1799) == (0, 50)  # no rate is cached for less than half its hour
    _, quoted = await cached(2700)
    assert 0 < quoted < 50  # at the cache's own 0.1 none would have expired yet
    assert await cached(3660) == (0, 0)


def test_a_response_key_tells_apart_what_the_path_and_the_query_do_not() -> None:
    db, app = Database(), FastAPI()
    pages = Cache().namespace("page", ttl=60)

    # --8<-- [start:response-key]
    # The response depends on the caller's country, which a dependency derives from the
    # client address: it is in neither the path nor the query. `key=` names the endpoint
    # argument to add to the cache key.
    @app.get("/shipping")
    @pages.response("shipping", key="country")
    async def shipping(country: Annotated[str, Depends(country_of)]) -> list[str]:
        return await db.shipping_options(country)

    # --8<-- [end:response-key]
    with TestClient(app, client=("203.0.113.5", 50000)) as from_nz:
        assert from_nz.get("/shipping").json() == ["courier", "post"]
        assert from_nz.get("/shipping").headers["cache-status"].startswith(HIT)
    with TestClient(app, client=("198.51.100.7", 50000)) as from_pt:
        assert from_pt.get("/shipping").json() == ["post"]  # not what was cached for NZ
    assert db.reads == ["shipping to NZ", "shipping to PT"]


def test_a_route_that_reads_the_query_off_the_request_adds_the_query_to_its_key() -> None:
    app = FastAPI()
    pages = Cache().namespace("page", ttl=60)

    # --8<-- [start:response-key-query]
    # The filters are whatever the request carries, so no parameter is declared.
    # `key=` adds the whole query string to the cache key.
    def query_string(request: Request) -> str:
        return request.url.query

    @app.get("/search")
    @pages.response("search", key=query_string)
    async def search(request: Request) -> dict[str, str]:
        return dict(request.query_params)

    # --8<-- [end:response-key-query]
    with TestClient(app) as client:
        assert client.get("/search?colour=red").json() == {"colour": "red"}
        assert client.get("/search?colour=blue").json() == {"colour": "blue"}  # not red's
        assert client.get("/search?colour=red").headers["cache-status"].startswith(HIT)


def test_a_route_given_no_resource_is_cached_under_its_endpoints_name() -> None:
    db, app = Database(), FastAPI()
    pages = Cache().namespace("page", ttl=60)

    # --8<-- [start:response-unnamed]
    # No resource is given, so the responses are cached under "products", the
    # endpoint's name.
    @app.get("/products")
    @pages.response()
    async def products() -> list[str]:
        return await db.products()

    @app.post("/products/restock")
    @pages.invalidates("products")
    async def restock() -> None:
        """Changes what `products` returns, so what was cached of it is invalidated."""

    # --8<-- [end:response-unnamed]
    with TestClient(app) as client:
        assert client.get("/products").json() == ["tea", "cups"]
        assert client.get("/products").headers["cache-status"].startswith(HIT)
        client.post("/products/restock")
        assert client.get("/products").headers["cache-status"] == "paceapi; fwd=miss; stored"
    assert db.reads == ["products", "products"]


def test_a_shared_route_keeps_one_response_for_every_caller_it_lets_in() -> None:
    db, app = Database(), FastAPI()
    pages = Cache().namespace("page", ttl=60)

    # --8<-- [start:response-shared]
    # The catalogue is the same for every signed-in user, so one copy serves them all
    # instead of one copy per credential. The route's dependencies still run on every
    # request.
    @app.get("/catalog")
    @pages.response("catalog", shared=True)
    async def catalog(user: CurrentUser) -> list[str]:
        return await db.products()

    # --8<-- [end:response-shared]
    with TestClient(app) as client:
        assert client.get("/catalog", headers=ADA).json() == ["tea", "cups"]
        hers = client.get("/catalog", headers=GRACE)
        assert hers.json() == ["tea", "cups"]
        assert hers.headers["cache-status"].startswith(HIT)  # what Ada's request cached
        # No shared cache may store it.
        assert hers.headers["cache-control"].startswith("private, max-age=")
        assert client.get("/catalog").status_code == 401
    assert db.reads == ["products"]


def test_a_cache_told_which_headers_say_who_is_calling_keeps_a_response_for_each() -> None:
    db, app = Database(), FastAPI()
    # --8<-- [start:credentials]
    # Callers sign in with a bearer token, a session cookie or an `X-API-Key` header.
    # Each caller's responses are cached separately, keyed on the values of all three.
    cache = Cache(credentials=["Authorization", "Cookie", "X-API-Key"])
    # --8<-- [end:credentials]
    accounts = cache.namespace("account", ttl=60)

    @app.get("/usage")
    @accounts.response("usage")
    async def usage(customer: Annotated[str, Depends(current_customer)]) -> dict[str, str]:
        return await db.usage_of(customer)

    acme, globex = {"X-API-Key": "acme-key"}, {"X-API-Key": "globex-key"}
    with TestClient(app) as client:
        assert client.get("/usage", headers=acme).json()["customer"] == "acme"
        theirs = client.get("/usage", headers=globex)
        assert theirs.json()["customer"] == "globex"  # not what was cached for acme
        assert theirs.headers["cache-control"] == "private, max-age=60"
        assert theirs.headers["vary"] == "Authorization, Cookie, X-API-Key"
        assert client.get("/usage", headers=acme).headers["cache-status"].startswith(HIT)
    assert db.reads == ["usage of acme", "usage of globex"]


def test_a_cache_given_a_caller_key_keeps_one_response_for_each_user() -> None:
    db, app = Database(), FastAPI()
    sessions = {"Bearer a1": 1, "Bearer a2": 1, "Bearer g1": 2}  # user 1 is signed in twice

    # --8<-- [start:caller]
    def current_user_id(authorization: Annotated[str | None, Header()] = None) -> int | None:
        return sessions.get(authorization or "")  # your own sign-in: `None` for a visitor

    def caller(user_id: Annotated[int | None, Depends(current_user_id)]) -> str | None:
        return None if user_id is None else str(user_id)

    # One cached copy for each user, whichever token or cookie the request carries.
    cache = Cache(caller=caller)
    users = cache.namespace("user", ttl=60)

    @app.get("/me")
    @users.response("profile")
    async def me(user_id: Annotated[int | None, Depends(current_user_id)]) -> dict[str, str]:
        if user_id is None:
            raise HTTPException(401, "Not signed in")
        return await db.profile_of(user_id)

    # --8<-- [end:caller]
    with TestClient(app) as client:
        assert client.get("/me", headers={"Authorization": "Bearer a1"}).json()["name"] == "User 1"
        again = client.get("/me", headers={"Authorization": "Bearer a2"})  # signed in again
        assert again.headers["cache-status"].startswith(HIT)
        assert again.headers["cache-control"].startswith("private, max-age=")
        theirs = client.get("/me", headers={"Authorization": "Bearer g1"})
        assert theirs.json()["name"] == "User 2"  # not what was cached for user 1
        assert client.get("/me").status_code == 401
    assert db.reads == ["profile of 1", "profile of 2"]


def test_a_caller_key_tells_apart_credentials_that_may_not_do_the_same() -> None:
    db, app = Database(), FastAPI()

    # --8<-- [start:caller-permissions]
    @dataclass(frozen=True)
    class Session:
        user_id: int
        read_only: bool = False  # an API token the user created, which may do less

    sessions = {
        "Bearer a1": Session(1),
        "Bearer a2": Session(1),
        "Bearer t1": Session(1, read_only=True),
    }

    def current_session(authorization: Annotated[str | None, Header()] = None) -> Session | None:
        return sessions.get(authorization or "")

    def caller(session: Annotated[Session | None, Depends(current_session)]) -> str | None:
        if session is None:
            return None
        # The response depends on what the credential may do, so that is part of the name.
        return f"{session.user_id}:{'read-only' if session.read_only else 'full'}"

    accounts = Cache(caller=caller).namespace("account", ttl=60)

    @app.get("/account")
    @accounts.response("account")
    async def account(
        session: Annotated[Session | None, Depends(current_session)],
    ) -> dict[str, str]:
        if session is None:
            raise HTTPException(401, "Not signed in")
        profile = await db.profile_of(session.user_id)
        return {**profile, "access": "read-only" if session.read_only else "full"}

    # --8<-- [end:caller-permissions]
    with TestClient(app) as client:
        full = [
            client.get("/account", headers={"Authorization": f"Bearer {t}"}) for t in ("a1", "a2")
        ]
        assert [each.json()["access"] for each in full] == ["full", "full"]
        assert full[1].headers["cache-status"].startswith(HIT)
        token = client.get("/account", headers={"Authorization": "Bearer t1"})
        assert token.json()["access"] == "read-only"  # not what was cached for a full session
    assert db.reads == ["profile of 1", "profile of 1"]


def test_a_header_a_security_scheme_reads_is_cached_by_once_the_cache_is_told_of_it(
    caplog: pytest.LogCaptureFixture,
) -> None:
    db, app = Database(), FastAPI()
    # --8<-- [start:security-scheme]
    api_key = APIKeyHeader(name="X-API-Key")
    # The route's security scheme reads `X-API-Key`, so the header says who is calling.
    # Listed here, each key gets its own cached copy. Left out, a request that carries
    # the header is not cached, and a warning names the header once for each route.
    cache = Cache(credentials=["Authorization", "Cookie", "X-API-Key"])
    accounts = cache.namespace("account", ttl=60)

    @app.get("/usage")
    @accounts.response("usage")
    async def usage(key: Annotated[str, Depends(api_key)]) -> dict[str, str]:
        return await db.usage_of(CUSTOMERS[key])

    # --8<-- [end:security-scheme]
    untold = Cache().namespace("account", ttl=60)

    @app.get("/untold")
    @untold.response("usage")
    async def not_cached(key: Annotated[str, Depends(api_key)]) -> dict[str, str]:
        return await db.usage_of(CUSTOMERS[key])

    acme, globex = {"X-API-Key": "acme-key"}, {"X-API-Key": "globex-key"}
    with caplog.at_level(logging.WARNING, logger="paceapi"), TestClient(app) as client:
        assert client.get("/usage", headers=acme).json()["customer"] == "acme"
        assert client.get("/usage", headers=globex).json()["customer"] == "globex"
        assert client.get("/usage", headers=acme).headers["cache-status"].startswith(HIT)
        assert not caplog.records
        for _ in range(2):
            theirs = client.get("/untold", headers=globex)
            assert theirs.headers["cache-status"] == BYPASSED
            assert theirs.headers["cache-control"] == "private"
    assert db.reads == ["usage of acme", "usage of globex", "usage of globex", "usage of globex"]
    (logged,) = [record.getMessage() for record in caplog.records]
    assert logged.startswith("not_cached(): a request that carries x-api-key was not cached.")


def test_a_user_starlette_authenticates_is_cached_a_response_of_their_own() -> None:
    db, sessions = Database(), {"Bearer a1": "ada", "Bearer g1": "grace"}

    # --8<-- [start:authenticated-user]
    class Member(SimpleUser):
        @property
        def identity(self) -> str:
            return self.username  # what the cache tells one user from another by

    class Sessions(AuthenticationBackend):
        async def authenticate(
            self, conn: HTTPConnection
        ) -> tuple[AuthCredentials, BaseUser] | None:
            name = sessions.get(conn.headers.get("Authorization", ""))
            return (AuthCredentials(["authenticated"]), Member(name)) if name else None

    app = FastAPI()
    app.add_middleware(AuthenticationMiddleware, backend=Sessions())
    accounts = Cache().namespace("account", ttl=60)  # no `credentials=`

    def signed_in(request: Request) -> str:
        user: BaseUser = request.user
        if not user.is_authenticated:
            raise HTTPException(401, "Not signed in")
        return user.identity

    @app.get("/usage")
    @accounts.response("usage")
    async def usage(customer: Annotated[str, Depends(signed_in)]) -> dict[str, str]:
        return await db.usage_of(customer)

    # --8<-- [end:authenticated-user]
    ada, grace = {"Authorization": "Bearer a1"}, {"Authorization": "Bearer g1"}
    with TestClient(app) as client:
        assert client.get("/usage").status_code == 401
        assert client.get("/usage", headers={"Authorization": "Bearer no"}).status_code == 401
        assert client.get("/usage", headers=ada).json()["customer"] == "ada"
        theirs = client.get("/usage", headers=grace)
        assert theirs.json()["customer"] == "grace"  # not what was cached for Ada
        assert theirs.headers["cache-control"] == "private, max-age=60"
        assert client.get("/usage", headers=ada).headers["cache-status"].startswith(HIT)
    assert db.reads == ["usage of ada", "usage of grace"]


def test_a_route_with_a_response_model_keeps_the_response_made_with_it() -> None:
    db, app = Database(), FastAPI()
    pages = Cache().namespace("page", ttl=60)

    # --8<-- [start:response-model]
    # The route declares its model with `response_model=`. The response FastAPI builds
    # with it is cached, whatever the endpoint's return annotation says.
    @app.get("/articles/{article_id}", response_model=Article)
    @pages.response("article")
    async def article(article_id: int) -> object:
        return {**(await db.article(article_id)).model_dump(), "draft": "not in the model"}

    # --8<-- [end:response-model]

    with TestClient(app) as client:
        made, again = client.get("/articles/7"), client.get("/articles/7")
        assert made.content == again.content == b'{"id":7,"title":"Tea"}'
        assert again.headers["cache-status"].startswith(HIT)
    assert db.reads == ["article 7"]


def test_a_ttl_on_a_route_comes_before_the_namespaces() -> None:
    clock, db, app = FrozenClock(), Database(), FastAPI()
    cache = Cache(clock=clock)
    # --8<-- [start:response-ttl]
    pages = cache.namespace("page", ttl=3600)

    # Stock levels change faster than the rest of the catalogue: this route's responses
    # expire after 15s instead of the namespace's hour.
    @app.get("/products/{product_id}/stock")
    @pages.response("stock", ttl=15)
    async def stock(product_id: int) -> dict[str, int]:
        return await db.stock_of(product_id)

    # --8<-- [end:response-ttl]
    with TestClient(app) as client:
        assert client.get("/products/1/stock").json() == {"in_stock": 40}
        clock.advance(14)
        assert client.get("/products/1/stock").headers["cache-status"] == f"{HIT}; ttl=1"
        clock.advance(1)
        assert client.get("/products/1/stock").json() == {"in_stock": 40}
    assert db.reads == ["stock of 1"] * 2  # loaded again, long before the namespace's hour


def test_a_client_is_told_how_long_to_keep_a_response_by_the_cache_the_namespace_or_the_route() -> (
    None
):
    clock, db, app = FrozenClock(), Database(), FastAPI()
    cache = Cache(clock=clock, ttl=300)
    # --8<-- [start:client-ttl]
    pages = cache.namespace("page", ttl=300)
    # A profile is invalidated when it changes, and a browser's copy would not be:
    # browsers are told to check with the server every time.
    users = cache.namespace("user", client_ttl=0)

    # Sent with `Cache-Control: max-age=300`, and on a hit with what is left of the 300s.
    @app.get("/products")
    @pages.response()
    async def products() -> list[str]:
        return await db.products()

    # Sent with `max-age=60` every time, however long the cached copy has left.
    @app.get("/products/{product_id}/stock")
    @pages.response(client_ttl=60)
    async def stock(product_id: int) -> dict[str, int]:
        return await db.stock_of(product_id)

    # Sent with `max-age=0`, the namespace's.
    @app.get("/users/{user_id}")
    @users.response()
    async def profile(user_id: int) -> dict[str, str]:
        return await db.profile_of(user_id)

    # --8<-- [end:client-ttl]
    with TestClient(app) as client:
        assert client.get("/products").headers["cache-control"] == "max-age=300"
        assert client.get("/products/1/stock").headers["cache-control"] == "max-age=60"
        assert client.get("/users/1").headers["cache-control"] == "max-age=0"
        clock.advance(100)
        assert client.get("/products").headers["cache-control"] == "max-age=200"
        assert client.get("/products/1/stock").headers["cache-control"] == "max-age=60"
        assert client.get("/users/1").headers["cache-control"] == "max-age=0"
    assert db.reads == ["products", "stock of 1", "profile of 1"]


def test_a_route_that_names_post_keeps_its_responses_by_what_its_key_reads() -> None:
    db, app = Database(), FastAPI()
    pages = Cache().namespace("page", ttl=60)

    # --8<-- [start:response-methods]
    def filters(query: SearchQuery) -> tuple[str, list[str]]:
        return query.text, sorted(query.tags)

    # The search filters are in the request body, which is not part of the cache key.
    # `methods=` caches the POST, and `key=` says what in the body identifies a search.
    @app.post("/search")
    @pages.response("search", methods=["POST"], key=filters)
    async def search(query: SearchQuery) -> list[str]:
        return await db.search(query.text, query.tags)

    # --8<-- [end:response-methods]
    with TestClient(app) as client:
        tea = client.post("/search", json={"text": "tea", "tags": ["loose", "green"]})
        again = client.post("/search", json={"text": "tea", "tags": ["green", "loose"]})
        assert tea.json() == again.json() == ["green tea", "loose tea"]
        assert again.headers["cache-status"].startswith(HIT)
        assert client.post("/search", json={"text": "cups"}).json() == []  # another search
    assert db.reads == ["search for tea", "search for cups"]


def test_the_middleware_keeps_responses_for_a_ttl_of_its_own() -> None:
    clock, db, app = FrozenClock(), Database(), FastAPI()
    cache = Cache(clock=clock)
    # --8<-- [start:middleware-ttl]
    pages = cache.namespace("pages", ttl=3600)
    # Responses cached by the middleware expire after 60s instead of the namespace's hour.
    app.add_middleware(ResponseCacheMiddleware, namespace=pages, resource="public", ttl=60)
    # --8<-- [end:middleware-ttl]

    @app.get("/products/{product_id}")
    async def product(product_id: int) -> dict[str, object]:
        return {"id": product_id, "name": await db.product(product_id)}

    with TestClient(app) as client:
        assert client.get("/products/1").json() == {"id": 1, "name": "tea"}
        clock.advance(59)
        assert client.get("/products/1").headers["cache-status"] == f"{HIT}; ttl=1"
        clock.advance(1)
        assert client.get("/products/1").json() == {"id": 1, "name": "tea"}
    assert db.reads == ["product 1"] * 2  # loaded again, long before the namespace's hour


def test_the_middleware_passes_on_a_request_that_carries_a_header_named_in_credentials() -> None:
    db, app = Database(), FastAPI()
    pages = Cache().namespace("pages", ttl=60)
    # --8<-- [start:middleware-credentials]
    # This API also identifies callers by `X-API-Key`. The list replaces the default, so
    # `Authorization` and `Cookie` are listed again. A request that carries any of the
    # three passes through to the app, and its response is not cached.
    app.add_middleware(
        ResponseCacheMiddleware,
        namespace=pages,
        resource="public",
        credentials=["Authorization", "Cookie", "X-API-Key"],
    )
    # --8<-- [end:middleware-credentials]

    @app.get("/prices")
    async def prices(x_api_key: Annotated[str | None, Header()] = None) -> dict[str, int]:
        return await db.prices_for(CUSTOMERS.get(x_api_key or ""))

    with TestClient(app) as client:
        assert client.get("/prices").json() == {"tea": 4}
        assert client.get("/prices").headers["cache-status"].startswith(HIT)
        for _ in range(2):
            theirs = client.get("/prices", headers={"X-API-Key": "acme-key"})
            assert theirs.json() == {"tea": 3}  # their own price, and not what anyone is sent
            assert theirs.headers["cache-status"] == BYPASSED
        assert client.get("/prices", headers=ADA).headers["cache-status"] == BYPASSED
    assert db.reads == [
        "prices for anyone",
        "prices for acme",
        "prices for acme",
        "prices for anyone",
    ]


def test_the_middleware_keeps_a_response_for_each_value_of_a_header_named_in_vary() -> None:
    db, app = Database(), FastAPI()
    pages = Cache().namespace("pages", ttl=60)
    # --8<-- [start:middleware-vary]
    # Pages are translated, so `Accept-Language` is part of the cache key. A response
    # whose own `Vary` names a header that is not listed here is not cached at all.
    app.add_middleware(
        ResponseCacheMiddleware, namespace=pages, resource="public", vary=["Accept-Language"]
    )
    # --8<-- [end:middleware-vary]

    @app.get("/welcome")
    async def welcome(response: Response, accept_language: Annotated[str, Header()]) -> str:
        response.headers["Vary"] = "Accept-Language"
        return await db.welcome_in(accept_language)

    french, english = {"Accept-Language": "fr"}, {"Accept-Language": "en"}
    with TestClient(app) as client:
        assert client.get("/welcome", headers=french).json() == "Bienvenue"
        assert client.get("/welcome", headers=english).json() == "Welcome"  # not the French
        again = client.get("/welcome", headers=french)
        assert again.json() == "Bienvenue"
        assert again.headers["cache-status"].startswith(HIT)
    assert db.reads == ["welcome in fr", "welcome in en"]


@pytest.mark.parametrize(("length", "reached"), [(64 * 1024, 1), (64 * 1024 + 1, 2)])
def test_the_middleware_keeps_no_response_longer_than_max_body(length: int, reached: int) -> None:
    app, calls = FastAPI(), [0]
    pages = Cache().namespace("pages", ttl=60)
    # --8<-- [start:middleware-max-body]
    # Buffer and cache responses of up to 64 KiB. A longer one streams through uncached.
    app.add_middleware(
        ResponseCacheMiddleware, namespace=pages, resource="public", max_body=64 * 1024
    )
    # --8<-- [end:middleware-max-body]

    @app.get("/export")
    async def export() -> PlainTextResponse:
        calls[0] += 1
        return PlainTextResponse("x" * length)

    with TestClient(app) as client:
        assert [len(client.get("/export").content) for _ in range(2)] == [length, length]
    assert calls[0] == reached


def test_the_middleware_given_an_entity_keeps_responses_for_each_caller_it_names() -> None:
    db, app = Database(), FastAPI()
    pages = Cache(clock=FrozenClock()).namespace("pages", ttl=60)
    # --8<-- [start:middleware-entity]
    # Each API key gets cached responses of its own, sent as `Cache-Control: private`.
    # The app does not run on a hit, so a revoked key is still answered until its
    # responses expire: keep `ttl=` short. A request without the header is not cached.
    # Listing the header in `credentials=` sends it as `Vary`, so a browser keeps each
    # key's responses apart as well.
    app.add_middleware(
        ResponseCacheMiddleware,
        namespace=pages,
        resource="api",
        ttl=30,
        entity=RequestHeader("X-API-Key"),
        credentials=["Authorization", "Cookie", "X-API-Key"],
    )
    # --8<-- [end:middleware-entity]

    @app.get("/usage")
    async def usage(customer: Annotated[str, Depends(current_customer)]) -> dict[str, str]:
        return await db.usage_of(customer)

    acme, globex = {"X-API-Key": "acme-key"}, {"X-API-Key": "globex-key"}
    with TestClient(app) as client:
        assert client.get("/usage", headers=acme).json()["customer"] == "acme"
        assert client.get("/usage", headers=globex).json()["customer"] == "globex"  # their own
        again = client.get("/usage", headers=acme)
        assert again.json()["customer"] == "acme"
        assert again.headers["cache-status"] == f"{HIT}; ttl=30"
        assert again.headers["cache-control"] == "private, max-age=30"
        assert "X-API-Key" in again.headers["vary"]
        nobody = client.get("/usage")
        assert (nobody.status_code, nobody.headers["cache-status"]) == (401, BYPASSED)
    assert db.reads == ["usage of acme", "usage of globex"]
