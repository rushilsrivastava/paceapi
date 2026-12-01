"""Static expectations about the public API, enforced by pyright and mypy.

Each `assert_type` fails type-checking if the API's types drift. The functions
also run under pytest, so every example here is real, working code.
"""

from typing import TYPE_CHECKING, Literal, assert_type

import paceapi
from paceapi import (
    MINUTE,
    SECOND,
    Decision,
    FixedWindow,
    Limiter,
    MemoryStore,
    Rate,
    SlidingWindow,
    TokenBucket,
)
from paceapi.clock import Clock
from paceapi.observe import DecisionEvent, Observer, StoreErrorEvent
from paceapi.rates import as_rate
from paceapi.stores.limiting import Algorithm, Bucket, LimiterStore, State, evaluate
from paceapi.testing import FrozenClock


def test_version_is_a_str() -> None:
    assert_type(paceapi.__version__, str)


def test_rates_have_the_documented_types() -> None:
    rate = Rate.parse("1/second")
    assert_type(rate, Rate)
    assert_type(rate.limit, int)
    assert_type(rate.period, float)
    assert_type(as_rate("5/minute"), Rate)
    assert_type(as_rate(rate), Rate)
    assert_type(MINUTE, float)
    assert_type(SECOND, float)


def test_decisions_have_the_documented_types() -> None:
    decision = Decision(
        allowed=True, rate=Rate(1, SECOND), remaining=0, reset_after=0.0, retry_after=0.0
    )
    assert_type(decision.allowed, bool)
    assert_type(decision.rate, Rate)
    assert_type(decision.limit, int)
    assert_type(decision.remaining, int)
    assert_type(decision.reset_after, float)
    assert_type(decision.retry_after, float)


def test_buckets_and_evaluate_have_the_documented_types() -> None:
    bucket = Bucket("k", FixedWindow(), Rate(5, MINUTE))
    assert_type(bucket.key, str)
    assert_type(bucket.algorithm, Algorithm)
    assert_type(bucket.rate, Rate)
    result = evaluate([bucket], [None], cost=1, force=False, now=0.0)
    assert_type(result, tuple[list[State] | None, list[Decision]])


def test_a_frozen_clock_has_the_documented_types() -> None:
    clock = FrozenClock(start=5.0)
    assert_type(clock.now(), float)
    assert_type(clock.advance(1.0), None)


def test_events_have_the_documented_types() -> None:
    decision = Decision(
        allowed=True, rate=Rate(1, SECOND), remaining=0, reset_after=0.0, retry_after=0.0
    )
    happened = DecisionEvent("user:1", "search", 1, decision)
    assert_type(happened.key, str)
    assert_type(happened.scope, str)
    assert_type(happened.cost, int)
    assert_type(happened.decision, Decision)
    failed = StoreErrorEvent(RuntimeError("down"), "allow")
    assert_type(failed.error, Exception)
    assert_type(failed.outcome, Literal["allow", "deny", "raise"])


def _name_of(algorithm: Algorithm) -> str:
    return algorithm.name


def _as_store(store: LimiterStore) -> LimiterStore:
    return store


def _as_clock(clock: Clock) -> Clock:
    return clock


def _as_observer(observer: Observer) -> Observer:
    return observer


def test_the_built_in_parts_satisfy_the_protocols() -> None:
    names = [_name_of(algorithm) for algorithm in (FixedWindow(), SlidingWindow(), TokenBucket())]
    assert names == ["fixed-window", "sliding-window", "token-bucket"]
    store = MemoryStore(max_entries=10)
    assert_type(len(store), int)
    assert _as_store(store) is store
    assert_type(_as_clock(FrozenClock()).now(), float)


class NamedAlgorithm:
    """An algorithm whose name is chosen per instance, as a third party might write."""

    def __init__(self, name: str) -> None:
        self.name = name

    def step(
        self, state: State | None, rate: Rate, now: float, cost: int, *, force: bool
    ) -> tuple[State, Decision]:
        raise NotImplementedError


class Counter:
    """An observer as a third party might write one."""

    def __init__(self) -> None:
        self.decisions = 0

    def on_decision(self, event: DecisionEvent) -> None:
        self.decisions += 1

    def on_store_error(self, event: StoreErrorEvent) -> None:
        raise NotImplementedError


def test_third_party_parts_satisfy_the_protocols() -> None:
    assert _name_of(NamedAlgorithm("custom")) == "custom"
    assert isinstance(_as_observer(Counter()), Counter)


async def limiter_and_store_calls_return_decisions(limiter: Limiter, store: MemoryStore) -> None:
    assert_type(await limiter.hit("k", "1/second", Rate(5, MINUTE)), Decision)
    bucket = Bucket("k", SlidingWindow(), Rate(5, MINUTE))
    assert_type(await store.apply([bucket], cost=1, force=False), list[Decision])
    assert_type(await store.apply([bucket], cost=1, force=False, now=0.0), list[Decision])


if TYPE_CHECKING:
    # Calls the type checkers must reject. Each ignore is itself checked, so if
    # one of these calls ever becomes valid, type-checking fails here.
    Rate("5", MINUTE)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]
    Limiter(on_store_error="ignore")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]
