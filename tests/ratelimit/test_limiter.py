"""The limiter: keys and rates in, one decision out."""

from collections.abc import Sequence

import pytest

from paceapi.errors import InvalidRateError
from paceapi.observe import DecisionEvent, StoreErrorEvent, StoreErrorPolicy
from paceapi.ratelimit.algorithms import FixedWindow
from paceapi.ratelimit.limiter import Limiter
from paceapi.rates import MINUTE, Rate
from paceapi.stores.limiting import Bucket, Decision
from paceapi.testing import FrozenClock

pytestmark = pytest.mark.anyio


class ExplodingStore:
    """A store that is down."""

    async def apply(
        self, buckets: Sequence[Bucket], *, cost: int, force: bool, now: float | None
    ) -> list[Decision]:
        msg = "store is down"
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


async def test_keys_and_scopes_are_separate_buckets_even_when_they_contain_the_separator() -> None:
    limiter = Limiter(clock=FrozenClock())
    assert (await limiter.check("a:b", "1/minute", scope="c")).allowed
    assert (await limiter.check("a", "1/minute", scope="b:c")).allowed
    assert (await limiter.check("b:c", "1/minute", scope="a")).allowed
    assert not (await limiter.check("a:b", "1/minute", scope="c")).allowed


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


async def test_a_repeated_rate_is_applied_once() -> None:
    limiter = Limiter(clock=FrozenClock(), algorithm=FixedWindow())
    decision = await limiter.check("u", "5/minute", Rate(5, MINUTE))
    assert decision.remaining == 4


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
