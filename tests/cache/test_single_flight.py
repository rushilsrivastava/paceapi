"""A missing value is loaded once, for everyone who asks for it at that moment."""

import asyncio
from collections.abc import Sequence
from typing import cast

import pytest

from paceapi import Cache, MemoryStore
from paceapi.observe import CacheErrorEvent, CacheEvent
from paceapi.stores.caching import Entry
from paceapi.testing import FrozenClock

pytestmark = pytest.mark.anyio


class Loader:
    """A way of making a value that waits to be let go, and counts how often it was begun."""

    def __init__(self) -> None:
        self.begun = 0
        self.go = asyncio.Event()
        self.result: object = {"name": "Ada"}

    async def __call__(self) -> object:
        self.begun += 1
        number = self.begun
        await self.go.wait()
        if isinstance(self.result, Exception):
            raise self.result
        return {"load": number, **cast("dict[str, object]", self.result)}


async def started(count: int = 5) -> None:
    for _ in range(count):
        await asyncio.sleep(0)


async def test_twenty_callers_at_once_load_the_value_once() -> None:
    users = Cache(clock=FrozenClock(), ttl=60).namespace("user")
    load = Loader()
    asking = [asyncio.create_task(users.entity(1).get_or_set("profile", load)) for _ in range(20)]
    await started()
    load.go.set()
    got = await asyncio.gather(*asking)
    assert load.begun == 1
    assert got == [{"load": 1, "name": "Ada"}] * 20
    assert len({id(value) for value in got}) == 20  # and each has a copy of its own
    assert await users.entity(1).get("profile") == {"load": 1, "name": "Ada"}


async def test_another_entity_or_resource_is_loaded_apart() -> None:
    users = Cache(clock=FrozenClock(), ttl=60).namespace("user")
    load = Loader()
    asking = [
        asyncio.create_task(users.entity(1).get_or_set("profile", load)),
        asyncio.create_task(users.entity(2).get_or_set("profile", load)),
        asyncio.create_task(users.entity(1).get_or_set("settings", load)),
    ]
    await started()
    load.go.set()
    await asyncio.gather(*asking)
    assert load.begun == 3


async def test_whoever_asks_after_an_invalidation_is_not_given_what_was_loading_before_it() -> None:
    users = Cache(clock=FrozenClock(), ttl=60).namespace("user")
    load = Loader()
    before = asyncio.create_task(users.entity(1).get_or_set("profile", load))
    await started()
    await users.entity(1).invalidate()  # what is being loaded was read before this
    after = asyncio.create_task(users.entity(1).get_or_set("profile", load))
    await started()
    assert load.begun == 2
    load.go.set()
    assert await before == {"load": 1, "name": "Ada"}
    assert await after == {"load": 2, "name": "Ada"}
    assert await users.entity(1).get("profile") == {"load": 2, "name": "Ada"}


async def test_values_declared_with_different_types_are_loaded_apart() -> None:
    things = Cache(clock=FrozenClock(), ttl=60).namespace("thing")
    go = asyncio.Event()
    begun: list[str] = []

    async def numbers() -> list[int]:
        begun.append("numbers")
        await go.wait()
        return [1, 2]

    async def words() -> list[str]:
        begun.append("words")
        await go.wait()
        return ["one", "two"]

    as_numbers = asyncio.create_task(things.get_or_set("it", numbers, type=list[int]))
    as_words = asyncio.create_task(things.get_or_set("it", words, type=list[str]))
    await started()
    go.set()
    assert await as_numbers == [1, 2]
    assert await as_words == ["one", "two"]
    assert begun == ["numbers", "words"]


async def test_a_load_that_fails_fails_for_everyone_and_keeps_nothing() -> None:
    users = Cache(clock=FrozenClock(), ttl=60).namespace("user")
    load = Loader()
    load.result = LookupError("no such user")
    asking = [asyncio.create_task(users.get_or_set("profile", load)) for _ in range(3)]
    await started()
    load.go.set()
    results = await asyncio.gather(*asking, return_exceptions=True)
    assert [type(result) for result in results] == [LookupError] * 3
    assert load.begun == 1
    load.result = {"name": "Ada"}
    assert await users.get_or_set("profile", load) == {"load": 2, "name": "Ada"}


async def test_a_caller_being_cancelled_leaves_the_others_the_value_and_it_is_kept() -> None:
    users = Cache(clock=FrozenClock(), ttl=60).namespace("user")
    load = Loader()
    first = asyncio.create_task(users.get_or_set("profile", load))
    await started()
    others = [asyncio.create_task(users.get_or_set("profile", load)) for _ in range(2)]
    await started()
    others[0].cancel()
    await started()
    load.go.set()
    assert list(await asyncio.gather(first, others[1])) == [{"load": 1, "name": "Ada"}] * 2
    assert await users.get("profile") == {"load": 1, "name": "Ada"}
    assert load.begun == 1


async def test_a_value_is_not_made_with_what_belonged_to_a_caller_that_has_gone() -> None:
    # A request's database session is closed when the request is over. What was being
    # loaded with it stops there, and whoever is waiting loads with their own.
    users = Cache(clock=FrozenClock(), ttl=60).namespace("user")
    begun, go = asyncio.Event(), asyncio.Event()
    closed: list[str] = []

    async def asking(name: str) -> object:
        async def load() -> object:
            begun.set()
            await go.wait()
            return {"with": name, "closed": name in closed}

        try:
            return await users.get_or_set("profile", load)
        finally:
            closed.append(name)  # as a dependency closes a session when its request is over

    first = asyncio.create_task(asking("the first"))
    await begun.wait()
    others = [asyncio.create_task(asking(name)) for name in ("the second", "the third")]
    await started()
    first.cancel()
    await started()
    go.set()
    one, other = await asyncio.gather(*others)
    assert one == other
    assert one in ({"with": "the second", "closed": False}, {"with": "the third", "closed": False})
    assert await users.get("profile") == one


async def test_when_every_caller_is_cancelled_nothing_is_loaded_or_kept() -> None:
    users = Cache(clock=FrozenClock(), ttl=60).namespace("user")
    load = Loader()
    asking = [asyncio.create_task(users.get_or_set("profile", load)) for _ in range(3)]
    await started()
    for task in asking:
        task.cancel()
    await asyncio.gather(*asking, return_exceptions=True)
    load.go.set()
    await started()
    assert await users.get("profile") is None


class Unreadable:
    """A memory store that cannot be read."""

    def __init__(self) -> None:
        self.inner = MemoryStore()

    async def read(
        self, key: str, tokens: Sequence[str], *, now: float | None
    ) -> tuple[Entry | None, tuple[str, ...]]:
        msg = "the store cannot read"
        raise ConnectionError(msg)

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
        return await self.inner.write(
            key, value, tokens=tokens, seen=seen, ttl=ttl, now=now, renew=renew
        )

    async def remove(self, key: str, *, renew: str | None = None) -> None:
        await self.inner.remove(key, renew=renew)

    async def replace(self, token: str) -> None:
        await self.inner.replace(token)

    async def sweep(self, prefix: str) -> int:
        return await self.inner.sweep(prefix)


async def test_with_the_store_unreadable_nobody_is_given_what_another_caller_was_loading() -> None:
    # Without the tokens there is no telling a question asked before an invalidation
    # from one asked after it. So each caller loads for itself, as with no cache at all.
    users = Cache(Unreadable(), clock=FrozenClock(), ttl=60).namespace("user")
    load = Loader()
    before = asyncio.create_task(users.get_or_set("profile", load))
    await started()
    await users.invalidate("profile")
    after = asyncio.create_task(users.get_or_set("profile", load))
    await started()
    assert load.begun == 2
    load.go.set()
    assert await before == {"load": 1, "name": "Ada"}
    assert await after == {"load": 2, "name": "Ada"}


async def test_a_value_can_be_asked_for_while_it_is_being_made() -> None:
    things = Cache(clock=FrozenClock(), ttl=60).namespace("thing")

    async def inner() -> str:
        return "inner"

    async def outer() -> str:
        return f"outer of {await things.get_or_set('it', inner)}"

    assert await asyncio.wait_for(things.get_or_set("it", outer), 5) == "outer of inner"


class Listening:
    def __init__(self) -> None:
        self.outcomes: list[str] = []

    def on_cache(self, event: CacheEvent) -> None:
        self.outcomes.append(event.outcome)

    def on_cache_error(self, event: CacheErrorEvent) -> None: ...


async def test_everyone_who_waited_missed_and_the_value_was_set_once() -> None:
    listening = Listening()
    users = Cache(clock=FrozenClock(), ttl=60, observers=[listening]).namespace("user")
    load = Loader()
    asking = [asyncio.create_task(users.get_or_set("profile", load)) for _ in range(4)]
    await started()
    load.go.set()
    await asyncio.gather(*asking)
    assert sorted(listening.outcomes) == ["miss", "miss", "miss", "miss", "set"]
