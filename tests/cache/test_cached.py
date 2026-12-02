"""A function whose results are kept: `@ns.cached`."""

import asyncio
import inspect
from typing import TYPE_CHECKING, cast

import pytest
from pydantic import BaseModel

from paceapi import Cache, MemoryStore
from paceapi.observe import CacheErrorEvent, CacheEvent
from paceapi.testing import FrozenClock

if TYPE_CHECKING:
    from collections.abc import Callable
    from decimal import Decimal as OnlyForTheChecker

pytestmark = pytest.mark.anyio


class Profile(BaseModel):
    id: int
    name: str = "Ada"


async def test_a_cached_function_is_called_once_for_the_same_arguments() -> None:
    users = Cache(ttl=60).namespace("user")
    calls: list[tuple[int, int]] = []

    @users.cached("orders", scope="user_id")
    async def orders(user_id: int, page: int = 1) -> list[int]:
        calls.append((user_id, page))
        return [user_id, page]

    assert await orders(1) == [1, 1]
    assert await orders(1) == [1, 1]
    assert await orders(user_id=1) == [1, 1]  # by keyword, the same call
    assert await orders(1, 1) == [1, 1]  # the default written out, the same call
    assert await orders(1, page=2) == [1, 2]
    assert await orders(2) == [2, 1]
    assert calls == [(1, 1), (1, 2), (2, 1)]


async def test_a_cached_value_lives_under_its_resource_and_its_arguments() -> None:
    store, clock = MemoryStore(), FrozenClock()
    users = Cache(store, clock=clock, ttl=60).namespace("user")

    @users.cached("orders", scope="user_id")
    async def orders(user_id: int, page: int = 1) -> list[int]:
        return [user_id, page]

    await orders(7, page=2)
    key = "pace:c:user:e=7:orders:s4-pagei1-2s7-user_idi1-7"
    entry, _ = await store.read(key, [], now=clock.now())
    assert entry is not None
    assert entry.value.endswith(b"\n[7,2]")


async def test_invalidating_the_resource_covers_every_set_of_arguments() -> None:
    users = Cache(ttl=60).namespace("user")
    calls: list[int] = []

    @users.cached("orders", scope="user_id")
    async def orders(user_id: int, page: int = 1) -> list[int]:
        calls.append(page)
        return [user_id, page]

    await orders(1, 1)
    await orders(1, 2)
    await orders(2, 1)
    await users.scope(1).invalidate("orders")
    await orders(1, 1)
    await orders(1, 2)
    await orders(2, 1)  # another user's, and still cached
    assert calls == [1, 2, 1, 1, 2]


async def test_the_wrapper_is_the_function_to_anyone_who_looks() -> None:
    users = Cache(ttl=60).namespace("user")

    async def load_profile(user_id: int, *, fresh: bool = False) -> Profile:
        """Load one user's profile."""
        return Profile(id=user_id)

    wrapped = users.cached("profile", scope="user_id")(load_profile)
    assert inspect.signature(wrapped) == inspect.signature(load_profile)
    assert wrapped.__name__ == "load_profile"
    assert wrapped.__doc__ == "Load one user's profile."
    assert inspect.iscoroutinefunction(wrapped)


async def test_a_value_comes_back_as_what_the_function_says_it_returns() -> None:
    users = Cache(ttl=60).namespace("user")
    made: list[Profile] = []

    @users.cached("profile", scope="user_id")
    async def load_profile(user_id: int) -> Profile:
        made.append(Profile(id=user_id))
        return made[-1]

    first, second = await load_profile(1), await load_profile(1)
    assert first == second == Profile(id=1)
    assert type(second) is Profile
    assert first is not made[0]  # a copy the first time, as it is every time after
    assert len(made) == 1


async def test_the_type_can_be_given_where_the_function_does_not_say() -> None:
    users = Cache(ttl=60).namespace("user")

    @users.cached("profile", scope="user_id", type=Profile)
    async def load_profile(user_id: int):  # type: ignore[no-untyped-def]  # noqa: ANN202
        return Profile(id=user_id)

    await load_profile(1)
    assert type(await load_profile(1)) is Profile


async def test_a_function_that_does_not_say_what_it_returns_keeps_plain_json() -> None:
    users = Cache(ttl=60).namespace("user")

    @users.cached("numbers")
    async def numbers(count: int):  # type: ignore[no-untyped-def]  # noqa: ANN202
        return tuple(range(count))

    assert await numbers(3) == [0, 1, 2]
    assert await numbers(3) == [0, 1, 2]


async def test_a_return_type_that_cannot_be_worked_out_is_refused_when_decorating() -> None:
    users = Cache(ttl=60).namespace("user")

    async def load() -> "OnlyForTheChecker":  # a name that does not exist when this runs
        raise NotImplementedError

    with pytest.raises(TypeError, match=r"what load\(\) returns cannot be worked out.*type="):
        users.cached("thing")(load)


async def test_the_scope_can_be_worked_out_from_the_arguments() -> None:
    store, clock = MemoryStore(), FrozenClock()
    users = Cache(store, clock=clock, ttl=60).namespace("user")

    def within_tenant(tenant: str, user_id: int) -> str:
        return f"{tenant}/{user_id}"

    @users.cached("profile", scope=within_tenant)
    async def load_profile(tenant: str, user_id: int) -> dict[str, int]:
        return {"id": user_id}

    await load_profile("acme", 7)
    await users.scope("acme/7").invalidate()  # an entity that can be named, and so reached
    entry, _ = await store.read(
        "pace:c:user:e=acme%2F7:profile:s6-tenants4-acmes7-user_idi1-7", [], now=clock.now()
    )
    assert entry is not None


class Listening:
    def __init__(self) -> None:
        self.told: list[tuple[str | None, str | None, str | None, str]] = []

    def on_cache(self, event: CacheEvent) -> None:
        self.told.append((event.namespace, event.entity, event.resource, event.outcome))

    def on_cache_error(self, event: CacheErrorEvent) -> None: ...


async def test_a_call_with_no_scope_skips_the_cache_and_shares_nothing() -> None:
    # Someone who is not signed in has no entity to keep a value under. Keeping it
    # under a placeholder would hand one stranger's value to the next.
    listening = Listening()
    store = MemoryStore()
    users = Cache(store, ttl=60, observers=[listening]).namespace("user")
    calls: list[str] = []

    @users.cached("greeting", scope="user_id")
    async def greeting(user_id: int | None, name: str) -> str:
        calls.append(name)
        return f"hello {name}"

    assert await greeting(None, "one stranger") == "hello one stranger"
    assert await greeting(None, "another") == "hello another"
    assert await greeting(None, "another") == "hello another"
    assert calls == ["one stranger", "another", "another"]
    assert listening.told == [("user", None, "greeting", "skip")] * 3
    assert await store.sweep("pace:c:") == 0


async def test_on_a_handle_with_a_scope_the_values_belong_to_that_entity() -> None:
    users = Cache(ttl=60).namespace("user")
    calls: list[str] = []

    @users.scope(7).cached("settings")
    async def settings(theme: str) -> str:
        calls.append(theme)
        return theme

    await settings("dark")
    await users.scope(7).invalidate()
    await settings("dark")
    assert calls == ["dark", "dark"]
    with pytest.raises(TypeError, match="already has a scope"):
        users.scope(7).cached("settings", scope="theme")


async def test_the_key_can_be_some_of_the_arguments_by_name() -> None:
    users = Cache(ttl=60).namespace("user")
    calls: list[int] = []

    class Session:
        """Something handed to the function that says nothing about what was asked for."""

    @users.cached("orders", scope="user_id", key=("user_id", "page"))
    async def orders(db: Session, user_id: int, page: int = 1) -> list[int]:
        calls.append(page)
        return [user_id, page]

    assert await orders(Session(), 1) == [1, 1]
    assert await orders(Session(), 1) == [1, 1]  # another session, the same question
    assert await orders(Session(), 1, 2) == [1, 2]
    assert calls == [1, 2]

    @users.cached("first", key="page")
    async def first(db: Session, page: int) -> int:
        return page

    assert await first(Session(), 3) == 3


async def test_the_key_can_be_worked_out_from_the_arguments() -> None:
    users = Cache(ttl=60).namespace("user")
    calls: list[str] = []

    def however_it_was_typed(query: str) -> str:
        return query.strip().lower()

    @users.cached("search", key=however_it_was_typed)
    async def search(query: str) -> str:
        calls.append(query)
        return query.upper()

    assert await search(" Ada ") == " ADA "
    assert await search("ada") == " ADA "  # the same key, so what the first call made
    assert calls == [" Ada "]


async def test_an_argument_that_cannot_be_part_of_a_key_is_named_before_anything_runs() -> None:
    users = Cache(ttl=60).namespace("user")
    calls: list[int] = []

    class Session:
        pass

    @users.cached("orders")
    async def orders(db: Session, user_id: int) -> list[int]:
        calls.append(user_id)
        return [user_id]

    with pytest.raises(TypeError) as refused:
        await orders(Session(), 1)
    assert str(refused.value).startswith(
        "the argument 'db' of orders() holds a Session, which cannot be part of a cache key."
    )
    assert "key=" in str(refused.value)
    assert calls == []


async def test_a_method_says_which_arguments_count() -> None:
    items = Cache(ttl=60).namespace("item")
    loads: list[str] = []

    class Items:
        def __init__(self, name: str) -> None:
            self.name = name

        @items.cached("item", key=("item_id",))
        async def load(self, item_id: int) -> int:
            loads.append(self.name)
            return item_id * 2

    assert await Items("one").load(2) == 4
    assert await Items("other").load(2) == 4  # one cache for every instance
    assert loads == ["one"]


def by_account(account: int) -> int:
    return account


def by_another(user_id: int, other: int) -> int:
    return other


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"scope": "nobody"}, "scope names 'nobody', which is not an argument of load"),
        ({"key": ("user_id", "nothing")}, "key names 'nothing', which is not an argument of load"),
        ({"scope": by_account}, "scope takes 'account', which is not an argument"),
        ({"key": by_another}, "key takes 'other', which is not an argument"),
        ({"scope": 5}, "scope must be the name of an argument or a function of arguments"),
        ({"key": 5}, "key must be names of arguments or a function of arguments"),
        ({"key": ("user_id", 2)}, "key must be names of arguments or a function of arguments"),
    ],
)
async def test_a_scope_or_a_key_that_does_not_fit_the_function_is_refused_when_decorating(
    options: dict[str, object], message: str
) -> None:
    users = Cache(ttl=60).namespace("user")

    async def load(user_id: int) -> int:
        return user_id

    decorate = cast("Callable[..., Callable[[object], object]]", users.cached)
    with pytest.raises(TypeError, match=message):
        decorate("thing", **options)(load)


async def test_only_an_async_function_can_be_cached() -> None:
    users = Cache(ttl=60).namespace("user")

    def load(user_id: int) -> int:
        return user_id

    with pytest.raises(TypeError, match=r"cached\(\) is for async functions, and load is not one"):
        users.cached("thing")(load)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]


async def test_a_function_that_raises_keeps_nothing_and_is_called_again() -> None:
    users = Cache(ttl=60).namespace("user")
    calls: list[int] = []

    @users.cached("profile")
    async def load(user_id: int) -> int:
        calls.append(user_id)
        if len(calls) == 1:
            msg = "no such user"
            raise LookupError(msg)
        return user_id

    with pytest.raises(LookupError):
        await load(1)
    assert await load(1) == 1
    assert calls == [1, 1]


async def test_callers_at_the_same_moment_share_one_call() -> None:
    users = Cache(ttl=60).namespace("user")
    calls: list[int] = []
    go = asyncio.Event()

    @users.cached("profile", scope="user_id")
    async def load(user_id: int) -> int:
        calls.append(user_id)
        await go.wait()
        return user_id

    asking = [asyncio.create_task(load(1)) for _ in range(5)]
    for _ in range(5):
        await asyncio.sleep(0)
    go.set()
    assert await asyncio.gather(*asking) == [1] * 5
    assert calls == [1]


async def test_the_time_to_live_can_be_the_decorators_own() -> None:
    clock = FrozenClock()
    users = Cache(clock=clock, ttl=600).namespace("user")
    calls: list[int] = []

    @users.cached("profile", ttl=30)
    async def load(user_id: int) -> int:
        calls.append(user_id)
        return user_id

    await load(1)
    clock.advance(30)
    await load(1)
    assert calls == [1, 1]
    with pytest.raises(ValueError, match="ttl must be more than zero"):
        users.cached("profile", ttl=0)
    with pytest.raises(TypeError, match=r"cached\(\) needs to know how long"):
        Cache().namespace("user").cached("profile")
