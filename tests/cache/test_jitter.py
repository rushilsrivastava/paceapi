"""Values made at one moment do not all run out at one moment."""

import itertools

import pytest

from paceapi import Cache, MemoryStore
from paceapi.testing import FrozenClock

pytestmark = pytest.mark.anyio


async def one() -> int:
    return 1


async def lives(store: MemoryStore, clock: FrozenClock, keys: list[str]) -> list[float]:
    found: list[float] = []
    for key in keys:
        entry, _ = await store.read(key, [], now=clock.now())
        assert entry is not None
        found.append(entry.expires_in)
    return found


async def test_a_value_that_was_made_is_kept_for_a_little_less_than_its_time() -> None:
    store, clock = MemoryStore(), FrozenClock()
    things = Cache(store, clock=clock, ttl=100, jitter=0.2).namespace("thing")
    for number in range(50):
        await things.get_or_set(f"made-{number}", one)
    kept = await lives(store, clock, [f"pace:c:{{thing:-:made-{number}}}" for number in range(50)])
    assert all(80 <= life <= 100 for life in kept)
    assert len(set(kept)) > 40  # and hardly any two alike
    assert min(kept) < 90 < max(kept)


async def test_a_value_that_was_set_is_kept_for_exactly_what_was_said() -> None:
    store, clock = MemoryStore(), FrozenClock()
    things = Cache(store, clock=clock, ttl=100, jitter=0.2).namespace("thing")
    await things.set("set", 1)
    assert await lives(store, clock, ["pace:c:{thing:-:set}"]) == [100]


async def test_a_namespace_can_have_a_jitter_of_its_own() -> None:
    store, clock = MemoryStore(), FrozenClock()
    cache = Cache(store, clock=clock, ttl=100, jitter=0.5)
    steady = cache.namespace("steady", jitter=0)
    await steady.get_or_set("made", one)
    await steady.entity(1).get_or_set("made", one)
    assert await lives(store, clock, ["pace:c:{steady:-:made}", "pace:c:{steady:e=1}:made"]) == [
        100,
        100,
    ]
    spread = Cache(store, clock=clock, ttl=100, prefix="other").namespace("spread", jitter=0.5)
    for number in range(20):
        await spread.entity(number).get_or_set("made", one)
    kept = await lives(store, clock, [f"other:c:{{spread:e={n}}}:made" for n in range(20)])
    assert all(50 <= life <= 100 for life in kept)
    assert min(kept) < 80


async def made(number: int) -> int:
    return number


async def test_a_cached_functions_values_are_spread_and_the_time_they_may_be_stale_is_not() -> None:
    store, clock = MemoryStore(), FrozenClock()
    things = Cache(store, clock=clock, ttl=100, jitter=0.2).namespace("thing")
    cached = things.cached("made", stale=30)(made)
    for number in range(20):
        await cached(number)
    under = "pace:c:{thing:-:made}:tests.cache.test_jitter.made"
    keys = [f"{under}:s6-numberi{len(str(n))}-{n}" for n in range(20)]
    kept = await lives(store, clock, keys)
    assert all(110 <= life <= 130 for life in kept)  # the time to live, spread, and then 30
    assert min(kept) < 125


async def test_a_value_that_is_made_again_at_an_age_is_kept_for_its_whole_time() -> None:
    # Its age is told from how long it has left. Kept for less, it would look old at once.
    store, clock = MemoryStore(), FrozenClock()
    things = Cache(store, clock=clock, ttl=100, jitter=0.5).namespace("thing")
    cached = things.cached("made", refresh_after=50, stale=30)(made)
    for number in range(20):
        await cached(number)
    under = "pace:c:{thing:-:made}:tests.cache.test_jitter.made"
    keys = [f"{under}:s6-numberi{len(str(n))}-{n}" for n in range(20)]
    assert await lives(store, clock, keys) == [130] * 20


async def test_with_jitter_a_value_is_made_again_about_as_often_as_was_asked() -> None:
    clock = FrozenClock()
    cache = Cache(clock=clock, jitter=0.5)
    calls: list[float] = []

    @cache.namespace("thing", ttl=3600).cached("count", refresh_after=300)
    async def count() -> int:
        calls.append(clock.now())
        return len(calls)

    for _ in range(2000):  # a request every ten seconds, for five and a half hours
        await count()
        await cache.drain()
        clock.advance(10)
    gaps = [later - earlier for earlier, later in itertools.pairwise(calls)]
    assert all(150 <= gap <= 310 for gap in gaps)  # from half the age asked for, to all of it
    assert 67 <= len(calls) <= 134
    assert len({round(gap) for gap in gaps}) > 3  # and not all at the same age


@pytest.mark.parametrize("jitter", [-0.1, 1, 1.5, float("nan")])
def test_a_jitter_is_a_fraction_of_the_time_to_live(jitter: float) -> None:
    with pytest.raises(ValueError, match="jitter must be at least 0 and less than 1"):
        Cache(jitter=jitter)
    with pytest.raises(ValueError, match="jitter must be at least 0 and less than 1"):
        Cache().namespace("thing", jitter=jitter)


@pytest.mark.parametrize("jitter", ["0.1", True, None])
def test_a_jitter_is_a_number(jitter: object) -> None:
    with pytest.raises(TypeError, match="jitter must be a number"):
        Cache(jitter=jitter)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
