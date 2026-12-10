"""What a cache tells its observers, and what it does when its store fails."""

import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import cast

import pytest

from paceapi import Cache, MemoryStore
from paceapi.observe import CacheErrorEvent, CacheEvent, CacheObserver
from paceapi.stores.caching import Entry
from paceapi.testing import FrozenClock
from tests.cache.test_invalidation import WithoutSweep

pytestmark = pytest.mark.anyio


class Recorder:
    """An observer that remembers what it was told."""

    def __init__(self) -> None:
        self.events: list[CacheEvent] = []
        self.errors: list[CacheErrorEvent] = []

    def on_cache(self, event: CacheEvent) -> None:
        self.events.append(event)

    def on_cache_error(self, event: CacheErrorEvent) -> None:
        self.errors.append(event)

    def told(self) -> list[tuple[str | None, str | None, str | None, str]]:
        """What happened, in order, and then forgotten."""
        seen: list[tuple[str | None, str | None, str | None, str]] = [
            (event.namespace, event.entity, event.resource, event.outcome) for event in self.events
        ]
        self.events.clear()
        return seen


def watched(store: object = None) -> tuple[Cache, Recorder]:
    recorder = Recorder()
    cache = Cache(
        cast("MemoryStore | None", store), clock=FrozenClock(), ttl=60, observers=[recorder]
    )
    return cache, recorder


async def test_each_thing_a_cache_does_is_told_once() -> None:
    cache, recorder = watched()
    ada = cache.namespace("user").entity(42)
    await ada.get("profile")
    await ada.set("profile", "ada")
    await ada.get("profile")
    await ada.delete("profile")
    assert recorder.told() == [
        ("user", "42", "profile", "miss"),
        ("user", "42", "profile", "set"),
        ("user", "42", "profile", "hit"),
        ("user", "42", "profile", "delete"),
    ]


async def test_an_invalidation_says_how_much_it_covered() -> None:
    cache, recorder = watched()
    users = cache.namespace("user")
    await users.entity(42).invalidate("profile")
    await users.entity(42).invalidate()
    await users.invalidate()
    await cache.invalidate()
    assert recorder.told() == [
        ("user", "42", "profile", "invalidate"),
        ("user", "42", None, "invalidate"),
        ("user", None, None, "invalidate"),
        (None, None, None, "invalidate"),
    ]


async def test_a_purge_is_told_as_a_purge_and_not_as_an_invalidation_as_well() -> None:
    cache, recorder = watched()
    await cache.namespace("user").entity(42).purge()
    await cache.purge()
    assert recorder.told() == [("user", "42", None, "purge"), (None, None, None, "purge")]


async def test_get_or_set_tells_a_miss_and_a_set_and_after_that_a_hit() -> None:
    cache, recorder = watched()
    users = cache.namespace("user")

    async def make() -> str:
        return "made"

    await users.get_or_set("defaults", make)
    await users.get_or_set("defaults", make)
    assert recorder.told() == [
        ("user", None, "defaults", "miss"),
        ("user", None, "defaults", "set"),
        ("user", None, "defaults", "hit"),
    ]


async def test_something_in_the_store_that_cannot_be_read_back_is_told_as_a_miss() -> None:
    store, clock = MemoryStore(), FrozenClock()
    recorder = Recorder()
    users = Cache(store, clock=clock, ttl=60, observers=[recorder]).namespace("user")
    tokens = ["pace:t", "pace:t:user", "pace:t:{user:-:count}"]
    await store.write(
        "pace:c:{user:-:count}", b"not json", tokens=tokens, seen=None, ttl=60, now=clock.now()
    )
    assert await users.get("count") is None
    assert recorder.told() == [("user", None, "count", "miss")]


# An observer that misbehaves


class Raising:
    """An observer that fails every time it is told anything."""

    def on_cache(self, event: CacheEvent) -> None:
        msg = "the metrics client is broken"
        raise RuntimeError(msg)

    def on_cache_error(self, event: CacheErrorEvent) -> None:
        msg = "the metrics client is broken"
        raise RuntimeError(msg)


async def test_an_observer_that_raises_breaks_nothing_and_is_logged_now_and_then(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    moment = 1000.0
    monkeypatch.setattr("paceapi.cache._backend.monotonic", lambda: moment)
    later = Recorder()
    cache = Cache(clock=FrozenClock(), ttl=60, observers=[Raising(), later])
    users = cache.namespace("user")
    with caplog.at_level(logging.ERROR, logger="paceapi"):
        for _ in range(5):
            await users.set("count", 1)
        assert await users.get("count") == 1
        assert len(caplog.records) == 1
        assert "observer raised" in caplog.records[0].getMessage()
        moment += 60
        await users.get("count")
        assert len(caplog.records) == 2
    assert len(later.events) == 7  # the observer after the broken one was still told


class Awaiting:
    """An observer written as if a cache would await it."""

    async def on_cache(self, event: CacheEvent) -> None: ...

    def on_cache_error(self, event: CacheErrorEvent) -> None: ...


def test_an_observer_with_an_async_method_is_refused_when_the_cache_is_made() -> None:
    with pytest.raises(TypeError, match=r"Awaiting\.on_cache is async"):
        Cache(observers=[cast("CacheObserver", Awaiting())])


# A store that fails


class Failing:
    """A memory store in which the named calls raise."""

    def __init__(self, *broken: str) -> None:
        self.inner = MemoryStore()
        self.broken = set(broken)
        self.writes = 0

    def _check(self, call: str) -> None:
        if call in self.broken:
            msg = f"the store cannot {call}"
            raise ConnectionError(msg)

    async def read(
        self, key: str, tokens: Sequence[str], *, now: float | None
    ) -> tuple[Entry | None, tuple[str, ...]]:
        self._check("read")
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
        self.writes += 1
        self._check("write")
        return await self.inner.write(
            key, value, tokens=tokens, seen=seen, ttl=ttl, now=now, renew=renew
        )

    async def remove(self, key: str, *, renew: str | None = None) -> None:
        self._check("remove")
        await self.inner.remove(key, renew=renew)

    async def replace(self, token: str) -> None:
        self._check("replace")
        await self.inner.replace(token)

    async def sweep(self, prefix: str) -> int:
        self._check("sweep")
        return await self.inner.sweep(prefix)

    async def sweep_if(self, prefix: str, gone: Callable[[str], bool]) -> int:
        self._check("sweep_if")
        return await self.inner.sweep_if(prefix, gone)


def failures(recorder: Recorder) -> list[tuple[str | None, str | None, str | None, str, str]]:
    return [(e.namespace, e.entity, e.resource, e.operation, str(e.error)) for e in recorder.errors]


async def test_a_store_that_cannot_be_read_is_a_miss() -> None:
    cache, recorder = watched(Failing("read"))
    ada = cache.namespace("user").entity(42)
    assert await ada.get("profile", default="nothing") == "nothing"
    assert failures(recorder) == [("user", "42", "profile", "get", "the store cannot read")]
    assert isinstance(recorder.errors[0].error, ConnectionError)
    assert recorder.errors[0].source == "store"
    assert recorder.told() == [("user", "42", "profile", "miss")]


async def test_get_or_set_still_gives_what_it_made_when_the_store_cannot_be_read() -> None:
    store = Failing("read")
    cache, recorder = watched(store)

    async def make() -> str:
        return "made"

    assert await cache.namespace("user").get_or_set("defaults", make) == "made"
    # Without knowing what the value would be written under, it is not written at all.
    assert store.writes == 0
    assert recorder.told() == [("user", None, "defaults", "miss")]


async def test_get_or_set_still_gives_what_it_made_when_the_store_cannot_be_written() -> None:
    cache, recorder = watched(Failing("write"))

    async def make() -> str:
        return "made"

    assert await cache.namespace("user").get_or_set("defaults", make) == "made"
    assert failures(recorder) == [("user", None, "defaults", "set", "the store cannot write")]
    assert recorder.told() == [("user", None, "defaults", "miss")]  # and no "set"


@pytest.mark.parametrize(
    ("broken", "operation"),
    [
        ("write", "set"),
        ("remove", "delete"),
        ("replace", "invalidate"),
        ("replace", "purge"),
    ],
)
async def test_a_change_the_store_could_not_make_is_an_error_for_whoever_asked(
    broken: str, operation: str
) -> None:
    # A value that was not replaced, or not invalidated, goes on being served. Whoever
    # asked for the change has to know that it did not happen.
    cache, recorder = watched(Failing(broken))
    ada = cache.namespace("user").entity(42)
    changes: dict[str, Callable[[], Awaitable[object]]] = {
        "set": lambda: ada.set("profile", "ada"),
        "delete": lambda: ada.delete("profile"),
        "invalidate": lambda: ada.invalidate("profile"),
        "purge": ada.purge,
    }
    with pytest.raises(ConnectionError, match=f"the store cannot {broken}"):
        await changes[operation]()
    resource = None if operation == "purge" else "profile"
    assert failures(recorder) == [("user", "42", resource, operation, f"the store cannot {broken}")]
    assert [failed.source for failed in recorder.errors] == ["store"]
    assert recorder.told() == []


async def test_a_purge_on_a_store_that_removes_nothing_is_still_told_as_a_purge() -> None:
    cache, recorder = watched(WithoutSweep())
    assert await cache.namespace("user").entity(42).purge() == 0
    assert await cache.purge() == 0
    assert recorder.told() == [("user", "42", None, "purge"), (None, None, None, "purge")]


async def test_a_purge_whose_sweep_fails_has_still_invalidated() -> None:
    store = Failing("sweep")
    cache, recorder = watched(store)
    await cache.namespace("user").set("defaults", "cached")
    with pytest.raises(ConnectionError, match="the store cannot sweep"):
        await cache.purge()
    assert failures(recorder) == [(None, None, None, "purge", "the store cannot sweep")]
    assert await cache.namespace("user").get("defaults") is None


async def test_a_store_that_fails_is_logged_now_and_then_with_nobody_watching(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # With no observer, the log is the only place an outage can be seen: every read is a
    # miss, and nothing else says why.
    moment = 1000.0
    monkeypatch.setattr("paceapi.cache._backend.monotonic", lambda: moment)
    cache = Cache(cast("MemoryStore", Failing("read")), clock=FrozenClock(), ttl=60)
    users = cache.namespace("user")
    with caplog.at_level(logging.INFO, logger="paceapi"):
        for _ in range(5):
            assert await users.get("count") is None
        assert len(caplog.records) == 1
        assert "The cache's store failed on get." in caplog.records[0].getMessage()
        assert isinstance(caplog.records[0].exc_info, tuple)
        assert isinstance(caplog.records[0].exc_info[1], ConnectionError)
        moment += 59
        assert await users.get("count") is None
        assert len(caplog.records) == 1
        moment += 1
        assert await users.get("count") is None
        assert len(caplog.records) == 2


async def a_read(cache: Cache) -> None:
    assert await cache.namespace("user").get("count") is None


async def a_value_made(cache: Cache) -> None:
    @cache.namespace("user").cached("count")
    async def count() -> int:
        return 1

    assert await count() == 1  # made, handed over, and not kept


async def a_set(cache: Cache) -> None:
    await cache.namespace("user").set("count", 1)


async def a_delete(cache: Cache) -> None:
    await cache.namespace("user").delete("count")


async def an_invalidation(cache: Cache) -> None:
    await cache.namespace("user").invalidate()


async def a_purge(cache: Cache) -> None:
    await cache.purge()


async def a_purge_of_other_releases(cache: Cache) -> None:
    await cache.purge_other_releases()


@pytest.mark.parametrize(("broken", "ask"), [("read", a_read), ("write", a_value_made)])
async def test_a_failure_the_cache_covers_for_is_logged_as_a_warning(
    broken: str, ask: Callable[[Cache], Awaitable[None]], caplog: pytest.LogCaptureFixture
) -> None:
    # The caller has what it asked for, so nothing has failed that somebody must look at.
    cache = Cache(cast("MemoryStore", Failing(broken)), clock=FrozenClock(), ttl=60)
    with caplog.at_level(logging.INFO, logger="paceapi"):
        await ask(cache)
    assert [record.levelname for record in caplog.records] == ["WARNING"]
    assert "The call went on without it" in caplog.records[0].getMessage()


@pytest.mark.parametrize(
    ("broken", "ask"),
    [
        ("write", a_set),
        ("remove", a_delete),
        ("replace", an_invalidation),
        ("sweep", a_purge),
        ("sweep_if", a_purge_of_other_releases),
    ],
)
async def test_a_failure_the_cache_raises_is_logged_as_an_error(
    broken: str, ask: Callable[[Cache], Awaitable[None]], caplog: pytest.LogCaptureFixture
) -> None:
    # Logged as well as raised: an invalidation is carried through when its caller has
    # gone, and then the log is the only place it is heard.
    cache = Cache(cast("MemoryStore", Failing(broken)), clock=FrozenClock(), ttl=60)
    with caplog.at_level(logging.INFO, logger="paceapi"), pytest.raises(ConnectionError):
        await ask(cache)
    assert [record.levelname for record in caplog.records] == ["ERROR"]
    assert "A change that fails is raised to its caller." in caplog.records[0].getMessage()


async def test_a_change_that_keeps_failing_is_logged_again_after_a_while(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    moment = 1000.0
    monkeypatch.setattr("paceapi.cache._backend.monotonic", lambda: moment)
    cache = Cache(cast("MemoryStore", Failing("replace")), clock=FrozenClock(), ttl=60)
    users = cache.namespace("user")
    with caplog.at_level(logging.INFO, logger="paceapi"):
        for later in (0, 59, 1):
            moment += later
            with pytest.raises(ConnectionError):
                await users.invalidate()
    assert [record.levelname for record in caplog.records] == ["ERROR", "ERROR"]


async def test_a_warning_does_not_keep_an_error_out_of_the_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    cache = Cache(cast("MemoryStore", Failing("read", "replace")), clock=FrozenClock(), ttl=60)
    users = cache.namespace("user")
    with caplog.at_level(logging.INFO, logger="paceapi"):
        assert await users.get("count") is None
        for _ in range(2):  # the same minute: the error is logged, and once
            with pytest.raises(ConnectionError):
                await users.invalidate()
    assert [record.levelname for record in caplog.records] == ["WARNING", "ERROR"]
    assert "The cache's store failed on invalidate." in caplog.records[1].getMessage()


class OnlyCounts:
    """Something with a store's name that keeps no values: a limiter's store, say."""

    async def read(self, key: str) -> None: ...


def test_something_that_cannot_keep_values_is_refused_when_the_cache_is_made() -> None:
    with pytest.raises(TypeError) as refused:
        Cache(cast("MemoryStore", OnlyCounts()))
    assert str(refused.value) == (
        "OnlyCounts cannot keep a cache's values: it has no write, remove or replace. "
        "A cache's store has read, write, remove and replace, as MemoryStore has."
    )
    with pytest.raises(TypeError, match=r"str cannot keep a cache's values: it has no read, "):
        Cache(cast("MemoryStore", "redis://localhost"))


async def test_observers_given_one_at_a_time_are_all_kept() -> None:
    # A generator can be gone through once. Checking the observers must not use it up.
    recorders = [Recorder(), Recorder()]
    one_at_a_time = cast("Sequence[CacheObserver]", (recorder for recorder in recorders))
    cache = Cache(ttl=60, observers=one_at_a_time)
    await cache.namespace("n").set("a", 1)
    assert [len(recorder.events) for recorder in recorders] == [1, 1]


async def test_a_value_that_arrives_out_of_date_is_not_told_as_set() -> None:
    cache, recorder = watched()
    ada = cache.namespace("user").entity(42)

    async def make() -> str:
        await ada.invalidate()  # what this is reading has changed
        return "out of date"

    assert await ada.get_or_set("profile", make) == "out of date"
    assert recorder.told() == [
        ("user", "42", "profile", "miss"),
        ("user", "42", None, "invalidate"),
    ]
