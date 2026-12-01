"""The limiter: keys and rates in, one decision out."""

import logging
from collections.abc import Sequence

import pytest

from paceapi.errors import InvalidRateError
from paceapi.observe import DecisionEvent, StoreErrorEvent, StoreErrorPolicy
from paceapi.ratelimit.algorithms import FixedWindow, SlidingWindow, TokenBucket
from paceapi.ratelimit.limiter import Limiter
from paceapi.rates import MINUTE, Rate
from paceapi.stores.limiting import Bucket, Decision
from paceapi.stores.memory import MemoryStore
from paceapi.testing import FrozenClock

pytestmark = pytest.mark.anyio


class ExplodingStore:
    """A store that is down."""

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision]:
        msg = "store is down"
        raise RuntimeError(msg)


class RelayStore:
    """A real store that records what it was asked, and can be taken down."""

    def __init__(self) -> None:
        self.inner = MemoryStore()
        self.calls: list[list[Bucket]] = []
        self.down = False

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision]:
        if self.down:
            msg = "store is down"
            raise RuntimeError(msg)
        self.calls.append(list(buckets))
        return await self.inner.apply(buckets, cost=cost, force=force, now=now)


class BrokenObserver:
    """An observer with a bug in it."""

    def on_decision(self, event: DecisionEvent) -> None:
        msg = "observer bug"
        raise RuntimeError(msg)

    def on_store_error(self, event: StoreErrorEvent) -> None:
        msg = "observer bug"
        raise RuntimeError(msg)


class Recorder:
    """An observer that remembers what it was told."""

    def __init__(self) -> None:
        self.decisions: list[DecisionEvent] = []
        self.errors: list[StoreErrorEvent] = []

    def on_decision(self, event: DecisionEvent) -> None:
        self.decisions.append(event)

    def on_store_error(self, event: StoreErrorEvent) -> None:
        self.errors.append(event)


async def test_allows_up_to_the_limit_then_denies() -> None:
    limiter = Limiter(clock=FrozenClock())
    decisions = [await limiter.check("u1", "2/minute") for _ in range(3)]
    assert [d.allowed for d in decisions] == [True, True, False]
    assert decisions[2].retry_after > 0
    assert decisions[2].limit == 2


async def test_the_clock_decides_when_the_limit_frees_up() -> None:
    clock = FrozenClock()
    limiter = Limiter(clock=clock, algorithm=FixedWindow())
    assert (await limiter.check("u", "1/minute")).allowed
    assert not (await limiter.check("u", "1/minute")).allowed
    clock.advance(60)
    assert (await limiter.check("u", "1/minute")).allowed


async def test_the_same_key_is_counted_separately_in_each_scope() -> None:
    limiter = Limiter(clock=FrozenClock())
    assert (await limiter.check("u", "1/minute", scope="search")).allowed
    assert (await limiter.check("u", "1/minute", scope="export")).allowed
    assert not (await limiter.check("u", "1/minute", scope="search")).allowed


async def test_a_separator_inside_a_key_or_scope_cannot_merge_two_buckets() -> None:
    limiter = Limiter(clock=FrozenClock())
    # Joined naively, both of these would be "a:b:c".
    assert (await limiter.check("c", "1/minute", scope="a:b")).allowed
    assert (await limiter.check("b:c", "1/minute", scope="a")).allowed


async def test_limiters_sharing_a_store_are_kept_apart_by_prefix_and_algorithm() -> None:
    store, clock = MemoryStore(), FrozenClock()
    first = Limiter(store, clock=clock, algorithm=FixedWindow(), on_store_error="raise")
    renamed = Limiter(
        store, clock=clock, algorithm=FixedWindow(), prefix="other", on_store_error="raise"
    )
    different = Limiter(store, clock=clock, algorithm=SlidingWindow(), on_store_error="raise")
    assert (await first.check("u", "1/minute")).allowed
    assert (await renamed.check("u", "1/minute")).allowed
    assert (await different.check("u", "1/minute")).allowed
    assert not (await first.check("u", "1/minute")).allowed


async def test_the_storage_key_format_is_stable() -> None:
    # Changing this format abandons every counter already in a shared store.
    store = RelayStore()
    await Limiter(store, algorithm=FixedWindow()).check("user:1", "5/minute", scope="search")
    assert [bucket.key for bucket in store.calls[0]] == ["pace:search:user%3A1:5/60s:fixed-window"]


async def test_a_forced_cost_is_counted_even_though_it_did_not_fit() -> None:
    clock = FrozenClock()
    limiter = Limiter(clock=clock, algorithm=TokenBucket())
    await limiter.check("u", "2/10 seconds", cost=2)
    forced = await limiter.check("u", "2/10 seconds", cost=2, force=True)
    assert not forced.allowed
    clock.advance(10)  # long enough to refill an empty bucket, but this one was in debt
    assert not (await limiter.check("u", "2/10 seconds", cost=2)).allowed
    clock.advance(10)
    assert (await limiter.check("u", "2/10 seconds", cost=2)).allowed


async def test_every_rate_must_fit_and_a_denial_consumes_none_of_them() -> None:
    limiter = Limiter(clock=FrozenClock(), algorithm=FixedWindow())
    first = await limiter.check("u", "1/second", "100/minute")
    second = await limiter.check("u", "1/second", "100/minute")
    assert first.allowed
    assert first.rate == Rate(1, 1.0)  # the tighter of two rates that both fitted
    assert not second.allowed
    assert second.rate == Rate(1, 1.0)
    peek = await limiter.check("u", "100/minute", cost=0)
    assert peek.remaining == 99


async def test_when_several_rates_deny_the_longest_wait_is_reported() -> None:
    limiter = Limiter(clock=FrozenClock(), algorithm=FixedWindow())
    await limiter.check("u", "1/second", "1/minute")
    denied = await limiter.check("u", "1/second", "1/minute")
    assert not denied.allowed
    assert denied.rate == Rate(1, MINUTE)
    assert denied.retry_after == pytest.approx(60.0)


async def test_the_tightest_rate_is_reported_whatever_order_the_rates_come_in() -> None:
    limiter = Limiter(clock=FrozenClock(), algorithm=FixedWindow())
    decision = await limiter.check("u", "100/minute", "1/second")
    assert decision.rate == Rate(1, 1.0)


async def test_a_repeated_rate_is_sent_to_the_store_once() -> None:
    store = RelayStore()
    limiter = Limiter(store, clock=FrozenClock(), algorithm=FixedWindow())
    decision = await limiter.check("u", "5/minute", Rate(5, MINUTE))
    assert decision.remaining == 4
    assert len(store.calls[0]) == 1


async def test_a_disabled_limiter_allows_everything_and_never_touches_the_store() -> None:
    limiter = Limiter(ExplodingStore(), enabled=False, on_store_error="raise")
    decision = await limiter.check("u", "1/minute")
    assert decision.allowed
    assert decision.remaining == 1


async def test_a_limiter_can_be_switched_off_and_on_again() -> None:
    limiter = Limiter(clock=FrozenClock())
    await limiter.check("u", "1/minute")
    limiter.enabled = False
    assert (await limiter.check("u", "1/minute")).allowed
    limiter.enabled = True
    assert not (await limiter.check("u", "1/minute")).allowed


@pytest.mark.parametrize(("policy", "allowed"), [("allow", True), ("deny", False)])
async def test_a_failing_store_follows_the_configured_policy(
    policy: StoreErrorPolicy, *, allowed: bool
) -> None:
    seen = Recorder()
    limiter = Limiter(ExplodingStore(), on_store_error=policy, observers=[seen])
    decision = await limiter.check("u", "5/minute")
    assert decision.allowed is allowed
    assert [(type(e.error), e.outcome) for e in seen.errors] == [(RuntimeError, policy)]
    assert seen.decisions == []


async def test_a_denial_caused_by_a_failing_store_asks_to_retry_shortly() -> None:
    limiter = Limiter(ExplodingStore(), on_store_error="deny")
    decision = await limiter.check("u", "5/minute")
    assert decision.remaining == 0
    assert decision.retry_after == 1.0


async def test_a_failing_store_can_be_made_to_raise_the_original_error() -> None:
    seen = Recorder()
    limiter = Limiter(ExplodingStore(), on_store_error="raise", observers=[seen])
    with pytest.raises(RuntimeError, match="store is down"):
        await limiter.check("u", "5/minute")
    assert [e.outcome for e in seen.errors] == ["raise"]


async def test_observers_see_each_combined_decision() -> None:
    seen = Recorder()
    limiter = Limiter(clock=FrozenClock(), observers=[seen])
    decision = await limiter.check("u", "5/minute", cost=2, scope="search")
    assert seen.decisions == [DecisionEvent("u", "search", 2, decision)]


async def test_bad_calls_fail_before_the_store_is_asked() -> None:
    limiter = Limiter(ExplodingStore(), on_store_error="raise")
    with pytest.raises(TypeError, match="at least one rate"):
        await limiter.check("u")
    with pytest.raises(ValueError, match="cost"):
        await limiter.check("u", "1/minute", cost=-1)
    with pytest.raises(InvalidRateError):
        await limiter.check("u", "often")


async def test_without_a_clock_the_store_uses_its_own() -> None:
    assert (await Limiter().check("u", "1/minute")).allowed


async def test_an_observer_that_raises_cannot_break_a_request(
    caplog: pytest.LogCaptureFixture,
) -> None:
    limiter = Limiter(clock=FrozenClock(), observers=[BrokenObserver()])
    assert (await limiter.check("u", "5/minute")).allowed
    assert "observer" in caplog.text


async def test_an_observer_that_raises_cannot_undo_the_store_error_policy() -> None:
    limiter = Limiter(ExplodingStore(), on_store_error="allow", observers=[BrokenObserver()])
    assert (await limiter.check("u", "5/minute")).allowed


async def test_a_store_outage_is_logged_once_and_so_is_the_recovery(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = RelayStore()
    limiter = Limiter(store, clock=FrozenClock())
    with caplog.at_level(logging.INFO, logger="paceapi"):
        store.down = True
        for _ in range(3):
            await limiter.check("u", "5/minute")
        store.down = False
        for _ in range(2):
            await limiter.check("u", "5/minute")
    assert [record.levelname for record in caplog.records] == ["ERROR", "INFO"]
    assert caplog.records[0].exc_info is not None
    assert "allowed" in caplog.records[0].getMessage()


def test_passing_a_class_where_an_instance_is_needed_fails_at_once() -> None:
    with pytest.raises(TypeError, match=r"TokenBucket\(\)"):
        Limiter(algorithm=TokenBucket)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]
    with pytest.raises(TypeError, match=r"MemoryStore\(\)"):
        Limiter(MemoryStore)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]
