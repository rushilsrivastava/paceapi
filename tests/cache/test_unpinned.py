"""What five wrong caches passed every test without: each has one here."""

import asyncio
from collections.abc import Sequence
from typing import cast

import pytest

from paceapi import Cache
from paceapi.observe import CacheErrorEvent, CacheEvent, CacheObserver
from paceapi.stores.caching import Entry
from paceapi.testing import FrozenClock
from tests.cache.test_events import Failing, failures, watched

pytestmark = pytest.mark.anyio


async def test_a_value_can_be_kept_for_less_than_a_second() -> None:
    clock = FrozenClock()
    users = Cache(clock=clock).namespace("user")
    await users.set("profile", "Ada", ttl=0.5)
    assert await users.get("profile") == "Ada"
    clock.advance(0.6)
    assert await users.get("profile") is None
    # And as the time a cache or a namespace keeps things for.
    quick = Cache(clock=clock, ttl=0.5).namespace("quick", ttl=0.25)
    await quick.set("thing", 1)
    assert await quick.get("thing") == 1


@pytest.mark.parametrize("operation", ["invalidate", "purge"])
async def test_a_whole_cache_that_could_not_be_changed_says_which_change_it_was(
    operation: str,
) -> None:
    cache, recorder = watched(Failing("replace"))
    with pytest.raises(ConnectionError, match="the store cannot replace"):
        await getattr(cache, operation)()
    assert failures(recorder) == [(None, None, None, operation, "the store cannot replace")]


class Noting(Failing):
    """A store that notes the name of everything written to it."""

    def __init__(self) -> None:
        super().__init__()
        self.written: list[str] = []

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
        self.written += [key, *tokens]
        return await super().write(
            key, value, tokens=tokens, seen=seen, ttl=ttl, now=now, renew=renew
        )


async def test_a_prefix_is_written_so_that_it_cannot_run_into_what_follows_it() -> None:
    # A colon parts the pieces of a name, and braces say which node of a cluster a name
    # lives on: a prefix that holds either is one piece all the same.
    store = Noting()
    cache = Cache(cast("None", store), ttl=60, prefix="shop:{eu}")
    await cache.namespace("user").set("profile", "Ada")
    assert store.written
    assert all(name.startswith("shop%3A%7Beu%7D:") for name in store.written)


class NeverRead(Failing):
    """A store whose reads never come back."""

    def __init__(self) -> None:
        super().__init__()
        self.reading = asyncio.Event()

    async def read(
        self, key: str, tokens: Sequence[str], *, now: float | None
    ) -> tuple[Entry | None, tuple[str, ...]]:
        self.reading.set()
        await asyncio.Event().wait()
        raise AssertionError


async def test_a_read_that_is_cancelled_is_cancelled_and_is_not_a_miss() -> None:
    # A caller who goes away is not a store that failed.
    store = NeverRead()
    cache, recorder = watched(store)
    users = cache.namespace("user")
    reading = asyncio.ensure_future(users.get("profile", default="nothing"))
    await store.reading.wait()
    reading.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reading
    assert recorder.errors == []


class AwaitingErrors:
    """An observer whose other method was written as if a cache would await it."""

    def on_cache(self, event: CacheEvent) -> None: ...

    async def on_cache_error(self, event: CacheErrorEvent) -> None: ...


def test_an_observer_whose_error_method_is_async_is_refused_too() -> None:
    with pytest.raises(TypeError, match=r"AwaitingErrors\.on_cache_error is async"):
        Cache(observers=[cast("CacheObserver", AwaitingErrors())])
