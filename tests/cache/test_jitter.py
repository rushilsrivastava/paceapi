"""Values made at one moment do not all run out at one moment."""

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
    kept = await lives(store, clock, [f"pace:c:thing:-:made-{number}" for number in range(50)])
    assert all(80 <= life <= 100 for life in kept)
    assert len(set(kept)) > 40  # and hardly any two alike
    assert min(kept) < 90 < max(kept)


async def test_a_value_that_was_set_is_kept_for_exactly_what_was_said() -> None:
    store, clock = MemoryStore(), FrozenClock()
    things = Cache(store, clock=clock, ttl=100, jitter=0.2).namespace("thing")
    await things.set("set", 1)
    assert await lives(store, clock, ["pace:c:thing:-:set"]) == [100]


async def test_a_namespace_can_have_a_jitter_of_its_own() -> None:
    store, clock = MemoryStore(), FrozenClock()
    cache = Cache(store, clock=clock, ttl=100, jitter=0.5)
    steady = cache.namespace("steady", jitter=0)
    await steady.get_or_set("made", one)
    await steady.scope(1).get_or_set("made", one)
    assert await lives(store, clock, ["pace:c:steady:-:made", "pace:c:steady:e=1:made"]) == [
        100,
        100,
    ]
    spread = Cache(store, clock=clock, ttl=100, prefix="other").namespace("spread", jitter=0.5)
    for number in range(20):
        await spread.scope(number).get_or_set("made", one)
    kept = await lives(store, clock, [f"other:c:spread:e={n}:made" for n in range(20)])
    assert all(50 <= life <= 100 for life in kept)
    assert min(kept) < 80


async def test_a_cached_functions_values_are_spread_and_the_time_they_may_be_stale_is_not() -> None:
    store, clock = MemoryStore(), FrozenClock()
    things = Cache(store, clock=clock, ttl=100, jitter=0.2).namespace("thing")

    @things.cached("made", stale=30)
    async def made(number: int) -> int:
        return number

    for number in range(20):
        await made(number)
    keys = [f"pace:c:thing:-:made:s6-numberi{len(str(n))}-{n}" for n in range(20)]
    kept = await lives(store, clock, keys)
    assert all(110 <= life <= 130 for life in kept)  # the time to live, spread, and then 30
    assert min(kept) < 125


@pytest.mark.parametrize("jitter", [-0.1, 1, 1.5, float("nan")])
def test_a_jitter_is_a_fraction_of_the_time_to_live(jitter: float) -> None:
    with pytest.raises(ValueError, match="jitter must be at least 0 and less than 1"):
        Cache(jitter=jitter)
    with pytest.raises(ValueError, match="jitter must be at least 0 and less than 1"):
        Cache().namespace("thing", jitter=jitter)


@pytest.mark.parametrize("jitter", ["0.1", True, None])
def test_a_jitter_is_a_number(jitter: object) -> None:
    with pytest.raises(TypeError, match="jitter must be a number"):
        Cache(jitter=jitter)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]
