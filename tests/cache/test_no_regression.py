"""What an app that kept its responses with fastapi-cache2 must not lose by moving here.

One test for each thing on the list, written as the migration guide says to write it.
"""

import asyncio
import json
import zlib
from collections.abc import Sequence
from typing import Annotated

import pytest
from fastapi import FastAPI, Header
from fastapi.testclient import TestClient
from pydantic import BaseModel
from redis.asyncio import RedisCluster

from paceapi import Cache, MemoryStore
from paceapi.stores.caching import Entry
from paceapi.stores.redis import RedisStore
from paceapi.testing import FrozenClock
from tests.integrations.responses import ADA, GRACE, CurrentUser, user_id
from tests.stores.conftest import cluster_client, prefix

__all__ = ["cluster_client", "prefix"]  # fixtures, shared with the store's tests

HIT = "paceapi; hit; ttl=60"
STORED = "paceapi; fwd=miss; stored"


class Item(BaseModel):
    name: str
    made: int


class Made:
    """Counts each time an endpoint is reached, to tell a kept response from a new one."""

    def __init__(self) -> None:
        self.times = 0

    def again(self) -> int:
        self.times += 1
        return self.times


def test_each_endpoint_has_a_time_to_live_of_its_own() -> None:
    clock, made, app = FrozenClock(), Made(), FastAPI()
    pages = Cache(clock=clock).namespace("page")

    @app.get("/brief")
    @pages.response("brief", ttl=10)
    async def brief() -> int:
        return made.again()

    @app.get("/lasting")
    @pages.response("lasting", ttl=600)
    async def lasting() -> int:
        return made.again()

    with TestClient(app) as client:
        assert [client.get("/brief").json(), client.get("/lasting").json()] == [1, 2]
        clock.advance(11)
        assert [client.get("/brief").json(), client.get("/lasting").json()] == [3, 2]


def test_each_user_has_responses_of_their_own() -> None:
    made, app = Made(), FastAPI()
    users = Cache(ttl=60, credentials=["Authorization"]).namespace("user")

    @app.get("/me")
    @users.response("me", entity=user_id)
    async def me(user: CurrentUser) -> str:
        return f"{user.name} {made.again()}"

    with TestClient(app) as client:
        assert client.get("/me", headers=ADA).json() == "Ada 1"
        assert client.get("/me", headers=GRACE).json() == "Grace 2"
        assert client.get("/me", headers=ADA).json() == "Ada 1"
        assert client.get("/me").status_code == 401  # and nobody who is not signed in


def test_a_key_can_take_parts_of_its_own() -> None:
    made, app = Made(), FastAPI()
    pages = Cache(ttl=60).namespace("page")

    @app.get("/prices")
    @pages.response("prices", key="x_currency")
    async def prices(x_currency: Annotated[str, Header()] = "USD") -> str:
        return f"{x_currency} {made.again()}"

    with TestClient(app) as client:
        assert client.get("/prices", headers={"X-Currency": "EUR"}).json() == "EUR 1"
        assert client.get("/prices", headers={"X-Currency": "NZD"}).json() == "NZD 2"
        assert client.get("/prices", headers={"X-Currency": "EUR"}).json() == "EUR 1"


class Squeezed:
    """A serializer of one's own: JSON, compressed."""

    name = "squeezed"

    def __init__(self) -> None:
        self.wrote: list[bytes] = []

    def fingerprint(self, kind: type[object] | None) -> str:
        return "any"

    def dumps(self, value: object, kind: type[object] | None) -> bytes:
        self.wrote.append(zlib.compress(json.dumps(value).encode()))
        return self.wrote[-1]

    def loads(self, data: bytes, kind: type[object] | None) -> object:
        return json.loads(zlib.decompress(data))


def test_values_are_kept_by_a_serializer_of_ones_own() -> None:
    made, app, squeezed = Made(), FastAPI(), Squeezed()
    pages = Cache(ttl=60, serializer=squeezed).namespace("page")

    async def read() -> dict[str, list[str]]:
        return {"words": ["again"] * 200, "made": [str(made.again())]}

    # A route's response is kept as the bytes that are sent. A value is the serializer's.
    @app.get("/words")
    async def words() -> dict[str, list[str]]:
        return await pages.get_or_set("words", read, type=dict[str, list[str]])

    with TestClient(app) as client:
        first = client.get("/words")
        assert client.get("/words").json() == first.json()
    assert made.times == 1
    assert len(squeezed.wrote) == 1
    assert len(squeezed.wrote[0]) * 10 < len(first.content)  # kept far shorter than it is sent


def test_an_endpoint_that_is_not_async_is_kept_as_well() -> None:
    made, app = Made(), FastAPI()
    pages = Cache(ttl=60).namespace("page")

    @app.get("/plain")
    @pages.response("plain")
    def plain() -> int:
        return made.again()

    with TestClient(app) as client:
        assert [client.get("/plain").json() for _ in range(3)] == [1, 1, 1]


def test_a_response_says_whether_it_came_from_the_cache() -> None:
    made, app = Made(), FastAPI()
    pages = Cache(clock=FrozenClock(), ttl=60).namespace("page")

    @app.get("/page")
    @pages.response("page")
    async def page() -> int:
        return made.again()

    with TestClient(app) as client:
        assert client.get("/page").headers["cache-status"] == STORED
        assert client.get("/page").headers["cache-status"] == HIT


def test_a_response_can_be_private_and_kept_by_the_browser_for_a_time_of_its_own() -> None:
    clock, made, app = FrozenClock(), Made(), FastAPI()
    users = Cache(clock=clock, credentials=["Authorization"]).namespace("user")

    @app.get("/me")
    @users.response("me", entity=user_id, ttl=300, client_ttl=30)
    async def me(user: CurrentUser) -> int:
        return made.again()

    with TestClient(app) as client:
        assert client.get("/me", headers=ADA).headers["cache-control"] == "private, max-age=30"
        clock.advance(31)  # the browser's copy is out of date, and the server's is not
        again = client.get("/me", headers=ADA)
        assert again.json() == 1
        assert again.headers["cache-control"] == "private, max-age=30"


class Search(BaseModel):
    words: str


def test_a_post_is_kept_when_it_is_asked_for() -> None:
    made, app = Made(), FastAPI()
    pages = Cache(ttl=60).namespace("page")

    def by_words(search: Search) -> str:
        return search.words

    @app.post("/search")
    @pages.response("search", methods=["POST"], key=by_words)
    async def search(search: Search) -> str:
        return f"{search.words} {made.again()}"

    @app.post("/unkept")
    @pages.response("unkept")
    async def unkept(search: Search) -> str:
        return f"{search.words} {made.again()}"

    with TestClient(app) as client:
        assert client.post("/search", json={"words": "tea"}).json() == "tea 1"
        assert client.post("/search", json={"words": "cups"}).json() == "cups 2"
        assert client.post("/search", json={"words": "tea"}).json() == "tea 1"
        # And only then: by default a POST always reaches its endpoint.
        assert [client.post("/unkept", json={"words": "tea"}).json() for _ in range(2)] == [
            "tea 3",
            "tea 4",
        ]


def test_one_switch_turns_all_of_it_off() -> None:
    made, app = Made(), FastAPI()
    cache = Cache(ttl=60)
    pages = cache.namespace("page")

    @app.get("/page")
    @pages.response("page")
    async def page() -> int:
        return made.again()

    with TestClient(app) as client:
        assert [client.get("/page").json() for _ in range(2)] == [1, 1]
        with cache.disabled():
            assert [client.get("/page").json() for _ in range(2)] == [2, 3]
        cache.enabled = False
        assert client.get("/page").json() == 4


def test_a_cache_can_be_made_switched_off_from_a_setting() -> None:
    made, app = Made(), FastAPI()
    pages = Cache(ttl=60, enabled=False).namespace("page")

    @app.get("/page")
    @pages.response("page")
    async def page() -> int:
        return made.again()

    with TestClient(app) as client:
        assert [client.get("/page").json() for _ in range(3)] == [1, 2, 3]


class Counting:
    """A memory store that notes each call made of it."""

    def __init__(self) -> None:
        self.inner = MemoryStore()
        self.calls: list[str] = []

    async def read(
        self, key: str, tokens: Sequence[str], *, now: float | None
    ) -> tuple[Entry | None, tuple[str, ...]]:
        self.calls.append("read")
        return await self.inner.read(key, tokens, now=now)

    async def write(  # noqa: PLR0913 - the protocol's own arguments
        self,
        key: str,
        value: bytes,
        *,
        tokens: Sequence[str],
        seen: Sequence[str] | None,
        ttl: float,
        now: float | None,
        renew: str | None = None,
    ) -> bool:
        self.calls.append("write")
        return await self.inner.write(
            key, value, tokens=tokens, seen=seen, ttl=ttl, now=now, renew=renew
        )

    async def remove(self, key: str, *, renew: str | None = None) -> None:
        self.calls.append("remove")
        await self.inner.remove(key, renew=renew)

    async def replace(self, token: str) -> None:
        self.calls.append("replace")
        await self.inner.replace(token)

    async def sweep(self, prefix: str) -> int:
        self.calls.append("sweep")
        return await self.inner.sweep(prefix)


@pytest.mark.anyio
async def test_clearing_a_namespace_is_one_step_however_much_is_in_it() -> None:
    # No scan and no list of keys to delete: one write, and everything under it is a miss.
    store = Counting()
    users = Cache(store, ttl=60).namespace("user")
    for user in range(500):
        await users.entity(user).set("profile", {"id": user})
    store.calls.clear()
    await users.invalidate()
    assert store.calls == ["replace"]
    assert await users.entity(7).get("profile") is None
    # Nothing was removed, and nothing had to be. That is housekeeping, for another time.
    assert await users.purge() == 500


def test_a_write_clears_what_it_made_out_of_date() -> None:
    made, app = Made(), FastAPI()
    users = Cache(ttl=60, credentials=["Authorization"]).namespace("user")

    @app.get("/me")
    @users.response("me", entity=user_id)
    async def me(user: CurrentUser) -> int:
        return made.again()

    @app.put("/me")
    @users.invalidates("me", entity=user_id)
    async def change(user: CurrentUser) -> str:
        return "changed"

    with TestClient(app) as client:
        assert [client.get("/me", headers=who).json() for who in (ADA, GRACE, ADA)] == [1, 2, 1]
        assert client.put("/me", headers=ADA).json() == "changed"
        assert client.get("/me", headers=ADA).json() == 3  # hers is made again
        assert client.get("/me", headers=GRACE).json() == 2  # and nobody else's


@pytest.mark.anyio
async def test_all_of_it_holds_on_a_redis_cluster(
    cluster_client: RedisCluster, prefix: str
) -> None:
    made = Made()
    cache = Cache(RedisStore(cluster_client), prefix=prefix, ttl=60)
    users = cache.namespace("user")

    @users.cached("item", entity="user")
    async def item(user: int, name: str) -> Item:
        return Item(name=name, made=made.again())

    @users.invalidates("item", entity="user")
    async def rename(user: int) -> None: ...

    # Many users and names: their keys fall in slots all over the cluster.
    first = [await item(user, name) for user in range(8) for name in ("tea", "cups")]
    assert [await item(user, name) for user in range(8) for name in ("tea", "cups")] == first
    await rename(3)
    assert (await item(3, "tea")).made == 17  # made again
    assert (await item(4, "tea")) == first[8]  # and nobody else's
    await users.invalidate()
    assert (await item(4, "tea")).made == 18

    # Values set and got by name, and one made once under the store's lock.
    await users.entity(5).set("item", first[0], type=Item)
    assert await users.entity(5).get("item", type=Item) == first[0]
    await users.entity(5).delete("item")
    assert await users.entity(5).get("item", type=Item) is None

    @users.cached("slow", entity="user", lock=True)
    async def slow(user: int) -> int:
        await asyncio.sleep(0.05)
        return made.again()

    one, same, other = await asyncio.gather(slow(6), slow(6), slow(7))
    assert one == same
    assert {one, other} == {19, 20}  # made twice in all, in whichever order
    assert await cache.purge() > 0
