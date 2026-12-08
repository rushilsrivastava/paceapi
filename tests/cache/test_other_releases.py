"""What other releases left in a store, removed by the release that is running now."""

import logging
from collections.abc import Awaitable, Callable

import pytest

from paceapi import Cache, MemoryStore
from paceapi.cache._names import of_another_release
from tests.cache.test_events import Failing, Recorder, failures
from tests.cache.test_invalidation import WithoutSweep

pytestmark = pytest.mark.anyio


def makes(value: str) -> Callable[[], Awaitable[str]]:
    async def make() -> str:
        return value

    return make


async def fill(cache: Cache, release: str) -> None:
    """Keep three values for a release, and one that every release shares."""
    users = cache.namespace("user")
    await users.entity(1).get_or_set("profile", makes(release))
    await users.get_or_set("count", makes(release))
    await users.cached("named", entity="user_id")(named)(1)
    await cache.namespace("geo", persistent=True).get_or_set("countries", makes("every"))


async def named(user_id: int) -> str:
    return f"user {user_id}"


async def left(cache: Cache) -> list[object]:
    """What a release can still read of what `fill` kept."""
    users = cache.namespace("user")
    return [
        await users.entity(1).get("profile"),
        await users.get("count"),
        await cache.namespace("geo", persistent=True).get("countries"),
    ]


async def test_what_other_releases_kept_is_removed_and_nothing_else_is() -> None:
    store = MemoryStore()
    # One release's name begins another's, and one is what another begins with.
    caches = {name: Cache(store, ttl=60, release=name) for name in ("9c2e", "9c2", "9c2e1")}
    for name, cache in caches.items():
        await fill(cache, name)
    assert await caches["9c2e"].purge_other_releases() == 6
    assert await left(caches["9c2e"]) == ["9c2e", "9c2e", "every"]  # and nothing is out of date
    assert await left(caches["9c2"]) == [None, None, "every"]
    assert await left(caches["9c2e1"]) == [None, None, "every"]
    assert await caches["9c2e"].purge_other_releases() == 0


async def test_a_release_is_told_from_another_by_its_whole_name_however_it_is_written() -> None:
    store = MemoryStore()
    plain, dotted = Cache(store, ttl=60, release="a"), Cache(store, ttl=60, release="a:b}:r=a")
    await fill(plain, "a")
    await fill(dotted, "a:b}:r=a")
    assert await dotted.purge_other_releases() == 3
    assert await left(dotted) == ["a:b}:r=a", "a:b}:r=a", "every"]
    await fill(plain, "a")
    assert await plain.purge_other_releases() == 3
    assert await left(plain) == ["a", "a", "every"]


async def test_a_cache_with_no_release_removes_what_every_release_kept() -> None:
    store = MemoryStore()
    plain, released = Cache(store, ttl=60), Cache(store, ttl=60, release="1f3a")
    await fill(released, "1f3a")
    # Values of no release, under names that look like a release's.
    await plain.namespace("user").entity(1).get_or_set("r=1f3a", makes("no release"))
    await plain.namespace("r=1f3a").get_or_set("r=1f3a", makes("no release"))
    assert await plain.purge_other_releases() == 3
    assert await left(released) == [None, None, "every"]
    assert await plain.namespace("user").entity(1).get("r=1f3a") == "no release"
    assert await plain.namespace("r=1f3a").get("r=1f3a") == "no release"


@pytest.mark.parametrize(
    ("key", "release", "another"),
    [
        ("pace:c:{user:-:count}:r=1f3a", "9c2e", True),
        ("pace:c:{user:-:count}:r=1f3a", "1f3a", False),
        ("pace:c:{user:-:count}:r=1f3a", None, True),
        ("pace:c:{user:-:count}:r=1f3a:named:1", "1f3a", False),
        ("pace:c:{user:-:count}:r=1f3a:named:1", "1f3", True),
        ("pace:c:{user:e=1}:r=1f3a:profile", "1f3a", False),
        ("pace:c:{user:e=1}:r=1f3a:profile", "1f3a:profile", True),
        ("pace:c:{user:e=1}:r=a%3Ab:profile", "a:b", False),
        ("pace:c:{user:-:count}", "1f3a", False),
        ("pace:c:{user:-:count}", None, False),
        ("pace:c:{user:e=1}:profile", "1f3a", False),
        ("pace:c:{user:e=1}:r%3D1f3a", "9c2e", False),
        ("pace:c:no tag at all", "9c2e", False),
    ],
)
def test_a_key_says_whether_its_value_is_another_releases(
    key: str, release: str | None, *, another: bool
) -> None:
    assert of_another_release(key, release) is another


async def test_it_is_told_as_a_purge_and_a_cache_that_is_off_asks_its_store_nothing() -> None:
    recorder = Recorder()
    store = MemoryStore()
    await fill(Cache(store, ttl=60, release="1f3a"), "1f3a")
    cache = Cache(store, ttl=60, release="9c2e", observers=[recorder])
    with cache.disabled():
        assert await cache.purge_other_releases() == 0
    assert recorder.told() == [(None, None, None, "skip")]
    assert await cache.purge_other_releases() == 3
    assert recorder.told() == [(None, None, None, "purge")]
    # Nothing was owed for the time it was off: what it kept is all still good.
    await fill(cache, "9c2e")
    with cache.disabled():
        await cache.purge_other_releases()
    assert await left(cache) == ["9c2e", "9c2e", "every"]


async def test_a_store_that_cannot_pick_what_it_removes_removes_nothing_and_says_so_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    recorder = Recorder()
    store = WithoutSweep()
    await fill(Cache(store, ttl=60, release="1f3a"), "1f3a")
    cache = Cache(store, ttl=60, release="9c2e", observers=[recorder])
    with caplog.at_level(logging.INFO, logger="paceapi"):
        with cache.disabled():
            assert await cache.purge_other_releases() == 0
        assert caplog.records == []
        assert await cache.purge_other_releases() == 0
        assert await cache.purge_other_releases() == 0
    assert [record.levelname for record in caplog.records] == ["WARNING"]
    assert caplog.records[0].getMessage() == (
        "This cache's store, WithoutSweep, cannot remove some of the values under a prefix. "
        "purge_other_releases() removed nothing: what other releases kept expires by its TTL."
    )
    assert store.replaced == []
    assert await left(Cache(store, ttl=60, release="1f3a")) == ["1f3a", "1f3a", "every"]
    assert recorder.told()[-1] == (None, None, None, "purge")


async def test_a_store_that_fails_is_an_error_for_whoever_asked() -> None:
    recorder = Recorder()
    cache = Cache(Failing("sweep_if"), ttl=60, release="9c2e", observers=[recorder])
    with pytest.raises(ConnectionError, match="the store cannot sweep_if"):
        await cache.purge_other_releases()
    assert failures(recorder) == [(None, None, None, "purge", "the store cannot sweep_if")]
    assert recorder.told() == []
