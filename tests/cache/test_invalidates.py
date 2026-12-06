"""A function that makes what is cached out of date: `@ns.invalidates`."""

import asyncio
import gc
import inspect
import logging
from collections.abc import Sequence

import pytest

from paceapi import Cache, MemoryStore
from paceapi.cache.namespace import Namespace
from paceapi.observe import CacheErrorEvent, CacheEvent
from paceapi.stores.caching import Entry

pytestmark = pytest.mark.anyio

PLACES = [(1, "profile"), (1, "settings"), (2, "profile")]


async def filled(users: Namespace) -> None:
    for user_id, resource in PLACES:
        await users.entity(user_id).set(resource, "cached")
    await users.set("defaults", "cached")


async def left(users: Namespace) -> list[tuple[int | None, str]]:
    found: list[tuple[int | None, str]] = [
        (user_id, resource)
        for user_id, resource in PLACES
        if await users.entity(user_id).get(resource) == "cached"
    ]
    if await users.get("defaults") == "cached":
        found.append((None, "defaults"))
    return found


async def test_one_resource_of_the_entity_the_call_was_about() -> None:
    users = Cache(ttl=60).namespace("user")
    await filled(users)

    @users.invalidates("profile", entity="user_id")
    async def rename(user_id: int, name: str) -> str:
        return name

    assert await rename(1, "Countess") == "Countess"
    assert await left(users) == [(1, "settings"), (2, "profile"), (None, "defaults")]


async def test_everything_of_the_entity_the_call_was_about() -> None:
    users = Cache(ttl=60).namespace("user")
    await filled(users)

    def whose(user_id: int) -> int:
        return user_id

    @users.invalidates(entity=whose)
    async def close_account(user_id: int) -> None: ...

    await close_account(1)
    assert await left(users) == [(2, "profile"), (None, "defaults")]


async def test_everything_in_the_namespace() -> None:
    users = Cache(ttl=60).namespace("user")
    await filled(users)

    @users.invalidates()
    async def import_users() -> None: ...

    await import_users()
    assert await left(users) == []


async def test_on_a_handle_with_a_scope() -> None:
    users = Cache(ttl=60).namespace("user")
    await filled(users)

    @users.entity(2).invalidates("profile")
    async def refresh() -> None: ...

    await refresh()
    assert await left(users) == [(1, "profile"), (1, "settings"), (None, "defaults")]
    with pytest.raises(TypeError, match="already has an entity"):
        users.entity(2).invalidates("profile", entity="user_id")


async def test_nothing_is_invalidated_when_the_function_raises() -> None:
    users = Cache(ttl=60).namespace("user")
    await filled(users)

    @users.invalidates("profile", entity="user_id")
    async def rename(user_id: int) -> None:
        msg = "the database said no"
        raise RuntimeError(msg)

    with pytest.raises(RuntimeError, match="the database said no"):
        await rename(1)
    assert len(await left(users)) == 4


async def test_a_scope_that_cannot_be_worked_out_stops_the_call_before_anything_is_changed() -> (
    None
):
    # Found out afterwards, the change would have been made and nothing invalidated.
    users = Cache(ttl=60).namespace("user")
    done: list[object] = []

    @users.invalidates("profile", entity="user_id")
    async def rename(user_id: object) -> None:  # an annotation that does not give it away
        done.append(user_id)

    with pytest.raises(TypeError, match="entity must be text, a whole number or a UUID"):
        await rename(1.5)
    assert done == []


class Listening:
    def __init__(self) -> None:
        self.outcomes: list[str] = []

    def on_cache(self, event: CacheEvent) -> None:
        self.outcomes.append(event.outcome)

    def on_cache_error(self, event: CacheErrorEvent) -> None: ...


async def test_a_call_with_no_scope_has_nothing_of_its_own_to_invalidate() -> None:
    listening = Listening()
    users = Cache(ttl=60, observers=[listening]).namespace("user")
    await filled(users)
    listening.outcomes.clear()

    @users.invalidates("profile", entity="user_id")
    async def rename(user_id: int | None) -> str:
        return "done"

    assert await rename(None) == "done"
    assert listening.outcomes == ["skip"]
    listening.outcomes.clear()
    assert len(await left(users)) == 4


@pytest.mark.parametrize("blank", ["", " ", "\t \n"])
async def test_a_call_with_a_blank_scope_has_nothing_to_invalidate_either(blank: str) -> None:
    # Nothing is ever kept for a blank entity, so the function runs and nothing is owed.
    listening = Listening()
    users = Cache(ttl=60, observers=[listening]).namespace("user")
    await filled(users)
    listening.outcomes.clear()
    done: list[str] = []

    @users.invalidates("profile", entity="user_id")
    async def rename(user_id: str) -> str:
        done.append(user_id)
        return "done"

    assert await rename(blank) == "done"
    assert done == [blank]
    assert listening.outcomes == ["skip"]
    listening.outcomes.clear()
    assert len(await left(users)) == 4


async def test_the_wrapper_is_the_function_to_anyone_who_looks() -> None:
    users = Cache(ttl=60).namespace("user")

    async def rename(user_id: int, name: str = "Ada") -> str:
        """Give a user another name."""
        return name

    wrapped = users.invalidates("profile", entity="user_id")(rename)
    assert inspect.signature(wrapped) == inspect.signature(rename)
    assert getattr(wrapped, "__name__", None) == "rename"
    assert wrapped.__doc__ == "Give a user another name."

    def not_async(user_id: int) -> None: ...

    with pytest.raises(TypeError, match=r"invalidates\(\) is for async functions"):
        users.invalidates("profile")(not_async)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    with pytest.raises(
        TypeError, match="entity names 'nobody', which is not an argument of rename"
    ):
        users.invalidates("profile", entity="nobody")(rename)
    with pytest.raises(ValueError, match="resource must not be empty"):
        users.invalidates("")


class CannotReplace:
    """A memory store that cannot invalidate anything."""

    def __init__(self) -> None:
        self.inner = MemoryStore()

    async def read(
        self, key: str, tokens: Sequence[str], *, now: float | None
    ) -> tuple[Entry | None, tuple[str, ...]]:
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
        return await self.inner.write(
            key, value, tokens=tokens, seen=seen, ttl=ttl, now=now, renew=renew
        )

    async def remove(self, key: str, *, renew: str | None = None) -> None:
        await self.inner.remove(key, renew=renew)

    async def replace(self, token: str) -> None:
        msg = "the store cannot replace"
        raise ConnectionError(msg)

    async def sweep(self, prefix: str) -> int:
        return await self.inner.sweep(prefix)


async def test_an_invalidation_that_fails_is_an_error_for_the_caller() -> None:
    # The function did its work, and what is cached is now out of date and still served.
    # Whoever called has to know.
    users = Cache(CannotReplace(), ttl=60).namespace("user")
    done: list[int] = []

    @users.invalidates("profile", entity="user_id")
    async def rename(user_id: int) -> None:
        done.append(user_id)

    with pytest.raises(ConnectionError, match="the store cannot replace"):
        await rename(1)
    assert done == [1]


class WaitsToReplace(CannotReplace):
    """A memory store whose invalidations wait to be let through, as a busy server's do."""

    def __init__(self) -> None:
        super().__init__()
        self.asked, self.go = asyncio.Event(), asyncio.Event()

    async def replace(self, token: str) -> None:
        self.asked.set()
        await self.go.wait()
        await self.inner.replace(token)


async def test_a_caller_cancelled_after_the_change_does_not_take_the_invalidation_with_it() -> None:
    # The function has made its change. If the invalidation were dropped with the
    # caller, what is cached would be out of date and served for its whole time.
    store = WaitsToReplace()
    cache = Cache(store, ttl=60, store_timeout=None)
    users = cache.namespace("user")
    await users.entity(1).set("profile", "as it was")
    done: list[int] = []

    @users.invalidates("profile", entity="user_id")
    async def rename(user_id: int) -> None:
        done.append(user_id)

    calling = asyncio.create_task(rename(1))
    await store.asked.wait()  # the function has returned, and the store has not answered
    calling.cancel()
    with pytest.raises(asyncio.CancelledError):
        await calling
    store.go.set()
    await cache.drain()
    assert done == [1]
    assert await users.entity(1).get("profile") is None


class FailsToReplace(WaitsToReplace):
    """A memory store whose invalidations wait, and then fail."""

    async def replace(self, token: str) -> None:
        self.asked.set()
        await self.go.wait()
        msg = "the store cannot replace"
        raise ConnectionError(msg)


async def test_an_invalidation_that_fails_after_its_callers_have_gone_is_not_left_lying_about(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The cache tells its observers and logs the failure once. The callers were
    # cancelled, so there is nobody to raise it to, and nothing for asyncio to report.
    store = FailsToReplace()
    cache = Cache(store, ttl=60, store_timeout=None)

    @cache.namespace("user").invalidates("profile", entity="user_id")
    async def rename(user_id: int) -> None: ...

    calling = [asyncio.create_task(rename(number)) for number in range(20)]
    await store.asked.wait()
    for _ in range(3):
        await asyncio.sleep(0)
    for task in calling:
        task.cancel()
    await asyncio.gather(*calling, return_exceptions=True)
    with caplog.at_level(logging.ERROR):
        store.go.set()
        await cache.drain()
        del calling
        gc.collect()
        await asyncio.sleep(0)
    assert [record.name for record in caplog.records] == ["paceapi"]


async def test_an_invalidation_that_fails_is_still_an_error_for_a_caller_who_waited() -> None:
    store = FailsToReplace()
    store.go.set()
    cache = Cache(store, ttl=60, store_timeout=None)

    @cache.namespace("user").invalidates("profile", entity="user_id")
    async def rename(user_id: int) -> None: ...

    with pytest.raises(ConnectionError, match="the store cannot replace"):
        await rename(1)
