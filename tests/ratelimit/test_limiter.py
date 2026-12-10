"""The limiter: keys and rates in, one decision out."""

import logging
import re
import sys
from collections.abc import Callable, Sequence
from typing import cast

import pytest

from paceapi.errors import InvalidRateError
from paceapi.observe import DecisionEvent, LimiterObserver, StoreErrorEvent
from paceapi.policies import StoreErrorPolicy
from paceapi.ratelimit.algorithms import FixedWindow, SlidingWindow, TokenBucket
from paceapi.ratelimit.headers import XRateLimitHeaders
from paceapi.ratelimit.limiter import Limiter
from paceapi.ratelimit.meter import Meter
from paceapi.rates import MINUTE, Rate
from paceapi.stores.limiting import Bucket, Decision
from paceapi.stores.memory import MemoryStore
from paceapi.stores.tiered import TieredStore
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


class AsyncObserver:
    """An observer written with async methods, which the limiter cannot call."""

    async def on_decision(self, event: DecisionEvent) -> None: ...

    async def on_store_error(self, event: StoreErrorEvent) -> None: ...


class Uptime:
    """Stands in for the monotonic clock that paces what gets logged."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def uptime(monkeypatch: pytest.MonkeyPatch) -> Uptime:
    fake = Uptime()
    monkeypatch.setattr("paceapi.ratelimit._reporting.monotonic", fake)
    return fake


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
    decisions = [await limiter.hit("u1", "2/minute") for _ in range(3)]
    assert [d.allowed for d in decisions] == [True, True, False]
    assert decisions[2].retry_after > 0
    assert decisions[2].limit == 2


async def test_the_clock_decides_when_the_limit_frees_up() -> None:
    clock = FrozenClock()
    limiter = Limiter(clock=clock, algorithm=FixedWindow())
    assert (await limiter.hit("u", "1/minute")).allowed
    assert not (await limiter.hit("u", "1/minute")).allowed
    clock.advance(60)
    assert (await limiter.hit("u", "1/minute")).allowed


async def test_the_same_key_is_counted_separately_in_each_scope() -> None:
    limiter = Limiter(clock=FrozenClock())
    assert (await limiter.hit("u", "1/minute", scope="search")).allowed
    assert (await limiter.hit("u", "1/minute", scope="export")).allowed
    assert not (await limiter.hit("u", "1/minute", scope="search")).allowed


async def test_a_separator_inside_a_key_or_scope_cannot_merge_two_buckets() -> None:
    limiter = Limiter(clock=FrozenClock())
    # Joined naively, both of these would be "a:b:c".
    assert (await limiter.hit("c", "1/minute", scope="a:b")).allowed
    assert (await limiter.hit("b:c", "1/minute", scope="a")).allowed


async def test_limiters_sharing_a_store_are_kept_apart_by_prefix_and_algorithm() -> None:
    store, clock = MemoryStore(), FrozenClock()
    first = Limiter(store, clock=clock, algorithm=FixedWindow(), on_store_error="raise")
    renamed = Limiter(
        store, clock=clock, algorithm=FixedWindow(), prefix="other", on_store_error="raise"
    )
    different = Limiter(store, clock=clock, algorithm=SlidingWindow(), on_store_error="raise")
    assert (await first.hit("u", "1/minute")).allowed
    assert (await renamed.hit("u", "1/minute")).allowed
    assert (await different.hit("u", "1/minute")).allowed
    assert not (await first.hit("u", "1/minute")).allowed


async def test_the_storage_key_format_is_stable() -> None:
    # Changing this format abandons every counter already in a shared store.
    store = RelayStore()
    await Limiter(store, algorithm=FixedWindow()).hit("user:1", "5/minute", scope="search")
    assert [bucket.key for bucket in store.calls[0]] == [
        "pace:{search:user%3A1}:5/60s:fixed-window"
    ]


def hash_tags(store: RelayStore) -> list[set[str]]:
    """For each call, the text a Redis cluster hashes to choose a slot for each key."""
    tags: list[set[str]] = []
    for call in store.calls:
        matches = [re.fullmatch(r"[^{}]+:\{([^{}]+)\}:[^{}]+", bucket.key) for bucket in call]
        assert all(matches), [bucket.key for bucket in call]
        tags.append({match[1] for match in matches if match is not None})
    return tags


async def test_the_buckets_of_one_call_share_a_cluster_slot() -> None:
    # A Redis cluster runs a script only if all its keys hash to one slot, and it
    # hashes just the part of a key that is between braces.
    store = RelayStore()
    limiter = Limiter(store, clock=FrozenClock(), prefix="a{b}")
    await limiter.hit("user:1", "1/second", "5/minute", "100/hour", scope="GET /items/{item_id}")
    await limiter.hit("user:2", "1/second", "5/minute", scope="GET /items/{item_id}")
    await limiter.hit("user:1", "1/second", "5/minute")
    one, other_caller, other_scope = hash_tags(store)
    assert len(store.calls[0]) == 3
    assert len(one) == len(other_caller) == len(other_scope) == 1
    assert len(one | other_caller | other_scope) == 3
    assert all(bucket.key.startswith("a%7Bb%7D:{") for bucket in store.calls[0])


async def test_a_forced_cost_is_counted_even_though_it_did_not_fit() -> None:
    clock = FrozenClock()
    limiter = Limiter(clock=clock, algorithm=TokenBucket())
    await limiter.hit("u", "2/10 seconds", cost=2)
    forced = await limiter.hit("u", "2/10 seconds", cost=2, force=True)
    assert not forced.allowed
    clock.advance(10)  # long enough to refill an empty bucket, but this one was in debt
    assert not (await limiter.hit("u", "2/10 seconds", cost=2)).allowed
    clock.advance(10)
    assert (await limiter.hit("u", "2/10 seconds", cost=2)).allowed


async def test_every_rate_must_fit_and_a_denial_consumes_none_of_them() -> None:
    limiter = Limiter(clock=FrozenClock(), algorithm=FixedWindow())
    first = await limiter.hit("u", "1/second", "100/minute")
    second = await limiter.hit("u", "1/second", "100/minute")
    assert first.allowed
    assert first.rate == Rate(1, 1.0)  # the tighter of two rates that both fitted
    assert not second.allowed
    assert second.rate == Rate(1, 1.0)
    peek = await limiter.hit("u", "100/minute", cost=0)
    assert peek.remaining == 99


async def test_when_several_rates_deny_the_longest_wait_is_reported() -> None:
    limiter = Limiter(clock=FrozenClock(), algorithm=FixedWindow())
    await limiter.hit("u", "1/second", "1/minute")
    denied = await limiter.hit("u", "1/second", "1/minute")
    assert not denied.allowed
    assert denied.rate == Rate(1, MINUTE)
    assert denied.retry_after == pytest.approx(60.0)


async def test_the_tightest_rate_is_reported_whatever_order_the_rates_come_in() -> None:
    limiter = Limiter(clock=FrozenClock(), algorithm=FixedWindow())
    decision = await limiter.hit("u", "100/minute", "1/second")
    assert decision.rate == Rate(1, 1.0)


async def test_a_repeated_rate_is_sent_to_the_store_once() -> None:
    store = RelayStore()
    limiter = Limiter(store, clock=FrozenClock(), algorithm=FixedWindow())
    decision = await limiter.hit("u", "5/minute", Rate(5, MINUTE))
    assert decision.remaining == 4
    assert len(store.calls[0]) == 1


async def test_a_disabled_limiter_allows_everything_and_never_touches_the_store() -> None:
    limiter = Limiter(ExplodingStore(), enabled=False, on_store_error="raise")
    decision = await limiter.hit("u", "1/minute")
    assert decision.allowed
    assert decision.remaining == 1


async def test_a_limiter_can_be_switched_off_and_on_again() -> None:
    limiter = Limiter(clock=FrozenClock())
    await limiter.hit("u", "1/minute")
    limiter.enabled = False
    assert (await limiter.hit("u", "1/minute")).allowed
    limiter.enabled = True
    assert not (await limiter.hit("u", "1/minute")).allowed


@pytest.mark.parametrize(("policy", "allowed"), [("allow", True), ("deny", False)])
async def test_a_failing_store_follows_the_configured_policy(
    policy: StoreErrorPolicy, *, allowed: bool
) -> None:
    seen = Recorder()
    limiter = Limiter(ExplodingStore(), on_store_error=policy, observers=[seen])
    decision = await limiter.hit("u", "5/minute")
    assert decision.allowed is allowed
    assert [(type(e.error), e.outcome) for e in seen.errors] == [(RuntimeError, policy)]
    assert seen.decisions == []


async def test_a_denial_caused_by_a_failing_store_asks_to_retry_shortly() -> None:
    limiter = Limiter(ExplodingStore(), on_store_error="deny")
    decision = await limiter.hit("u", "5/minute")
    assert decision.remaining == 0
    assert decision.retry_after == 1.0


async def test_a_failing_store_can_be_made_to_raise_the_original_error() -> None:
    seen = Recorder()
    limiter = Limiter(ExplodingStore(), on_store_error="raise", observers=[seen])
    with pytest.raises(RuntimeError, match="store is down"):
        await limiter.hit("u", "5/minute")
    assert [e.outcome for e in seen.errors] == ["raise"]


async def test_no_scope_is_none_and_an_empty_one_is_refused() -> None:
    limiter = Limiter(clock=FrozenClock(), algorithm=FixedWindow())
    first = await limiter.hit("user:1", "2/minute")
    second = await limiter.hit("user:1", "2/minute", scope=None)
    assert (first.remaining, second.remaining) == (1, 0)  # one bucket
    with pytest.raises(ValueError, match="scope must not be empty"):
        await limiter.hit("user:1", "2/minute", scope="")
    with pytest.raises(ValueError, match="scope must not be empty"):
        await limiter.hit("user:1", "2/minute", scope="  ")
    with pytest.raises(TypeError, match="scope must be a string or None"):
        await limiter.hit("user:1", "2/minute", scope=5)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


async def test_a_count_with_no_scope_tells_observers_none() -> None:
    seen = Recorder()
    limiter = Limiter(clock=FrozenClock(), observers=[seen])
    await limiter.hit("u", "5/minute")
    await limiter.hit("u", "5/minute", scope="search")
    assert [event.scope for event in seen.decisions] == [None, "search"]


async def test_observers_see_each_combined_decision() -> None:
    seen = Recorder()
    limiter = Limiter(clock=FrozenClock(), observers=[seen])
    decision = await limiter.hit("u", "5/minute", cost=2, scope="search")
    assert seen.decisions == [DecisionEvent("u", "search", 2, decision)]


async def test_bad_calls_fail_before_the_store_is_asked() -> None:
    limiter = Limiter(ExplodingStore(), on_store_error="raise")
    with pytest.raises(TypeError, match="at least one rate"):
        await limiter.hit("u")
    with pytest.raises(ValueError, match="cost"):
        await limiter.hit("u", "1/minute", cost=-1)
    with pytest.raises(InvalidRateError):
        await limiter.hit("u", "often")


async def test_without_a_clock_the_store_uses_its_own() -> None:
    assert (await Limiter().hit("u", "1/minute")).allowed


async def test_an_event_says_whether_the_count_was_forced() -> None:
    # Three kinds of event: an ordinary count, a look with a cost of zero, and a charge
    # that was counted whether or not it fitted. Anything that counts requests turned
    # away has to tell them apart.
    recorder = Recorder()
    limiter = Limiter(clock=FrozenClock(), algorithm=FixedWindow(), observers=[recorder])
    await limiter.hit("u", "2/minute")
    await limiter.hit("u", "2/minute", cost=0)
    await limiter.hit("u", "2/minute", cost=5, force=True)
    await limiter.hit("u", "2/minute", cost=0, force=True)  # told as it was asked
    told = [(event.cost, event.forced, event.decision.allowed) for event in recorder.decisions]
    assert told == [(1, False, True), (0, False, True), (5, True, False), (0, True, False)]


async def test_a_meter_charges_by_force_and_takes_without() -> None:
    recorder = Recorder()
    limiter = Limiter(clock=FrozenClock(), algorithm=FixedWindow(), observers=[recorder])
    meter = Meter(limiter, "u", "2/minute")
    await meter.hit()
    await meter.charge(3)
    assert [(event.cost, event.forced) for event in recorder.decisions] == [(1, False), (3, True)]


def test_an_event_made_by_hand_is_not_forced_unless_it_says_so() -> None:
    decision = Decision(
        allowed=True, rate=Rate(1, 60.0), remaining=0, reset_after=0.0, retry_after=0.0
    )
    assert not DecisionEvent("u", "search", 1, decision).forced
    assert DecisionEvent("u", "search", 1, decision, forced=True).forced


async def test_an_observer_that_raises_cannot_break_a_request(
    caplog: pytest.LogCaptureFixture,
) -> None:
    limiter = Limiter(clock=FrozenClock(), observers=[BrokenObserver()])
    assert (await limiter.hit("u", "5/minute")).allowed
    assert "observer" in caplog.text


async def test_an_observer_that_raises_cannot_undo_the_store_error_policy() -> None:
    limiter = Limiter(ExplodingStore(), on_store_error="allow", observers=[BrokenObserver()])
    assert (await limiter.hit("u", "5/minute")).allowed


async def test_a_store_outage_is_logged_once_however_many_requests_fail(
    caplog: pytest.LogCaptureFixture, uptime: Uptime
) -> None:
    store = RelayStore()
    store.down = True
    # No pause, so that all fifty requests reach the store and fail.
    limiter = Limiter(store, clock=FrozenClock(), store_cooldown=None)
    with caplog.at_level(logging.INFO, logger="paceapi"):
        for _ in range(50):
            await limiter.hit("u", "5/minute")
    # A warning: every request was answered, as `on_store_error="allow"` says.
    assert [record.levelname for record in caplog.records] == ["WARNING"]
    assert caplog.records[0].exc_info is not None
    assert "allowed" in caplog.records[0].getMessage()


async def test_intermittent_store_failures_do_not_flood_the_log(
    caplog: pytest.LogCaptureFixture, uptime: Uptime
) -> None:
    store = RelayStore()
    limiter = Limiter(store, clock=FrozenClock(), store_cooldown=None)
    with caplog.at_level(logging.INFO, logger="paceapi"):
        for index in range(100):
            store.down = index % 2 == 0
            await limiter.hit("u", "1000/minute")
    assert [record.levelname for record in caplog.records] == ["WARNING"]


async def test_an_outage_that_continues_is_logged_again_after_a_while(
    caplog: pytest.LogCaptureFixture, uptime: Uptime
) -> None:
    store = RelayStore()
    store.down = True
    # No pause after a failure, so that every request here reaches the store and fails:
    # this test is about how often that is logged.
    limiter = Limiter(store, clock=FrozenClock(), on_store_error="deny", store_cooldown=None)
    with caplog.at_level(logging.INFO, logger="paceapi"):
        await limiter.hit("u", "5/minute")
        uptime.now += 30
        await limiter.hit("u", "5/minute")
        uptime.now += 31
        await limiter.hit("u", "5/minute")
    # An error: requests are turned away, and no exception tells the app of it.
    assert [record.levelname for record in caplog.records] == ["ERROR", "ERROR"]
    assert "denied" in caplog.records[0].getMessage()


async def test_an_outage_that_requests_are_answered_through_is_logged_again_after_a_while(
    caplog: pytest.LogCaptureFixture, uptime: Uptime
) -> None:
    store = RelayStore()
    store.down = True
    limiter = Limiter(store, clock=FrozenClock(), store_cooldown=None)
    with caplog.at_level(logging.INFO, logger="paceapi"):
        await limiter.hit("u", "5/minute")
        uptime.now += 30
        await limiter.hit("u", "5/minute")
        uptime.now += 31
        await limiter.hit("u", "5/minute")
    assert [record.levelname for record in caplog.records] == ["WARNING", "WARNING"]


async def test_recovery_is_logged_once_the_store_has_stayed_up(
    caplog: pytest.LogCaptureFixture, uptime: Uptime
) -> None:
    store = RelayStore()
    limiter = Limiter(store, clock=FrozenClock(), store_cooldown=None)
    with caplog.at_level(logging.INFO, logger="paceapi"):
        store.down = True
        await limiter.hit("u", "5/minute")
        store.down = False
        await limiter.hit("u", "5/minute")  # too soon to call it recovered
        assert [record.levelname for record in caplog.records] == ["WARNING"]
        uptime.now += 61
        await limiter.hit("u", "5/minute")
        await limiter.hit("u", "5/minute")
    assert [record.levelname for record in caplog.records] == ["WARNING", "INFO"]


async def test_an_observer_that_keeps_raising_is_not_logged_on_every_request(
    caplog: pytest.LogCaptureFixture, uptime: Uptime
) -> None:
    limiter = Limiter(clock=FrozenClock(), observers=[BrokenObserver()])
    for _ in range(20):
        await limiter.hit("u", "100/minute")
    assert [record.levelname for record in caplog.records] == ["ERROR"]


async def test_a_very_long_key_is_stored_as_a_short_digest() -> None:
    store = RelayStore()
    limiter = Limiter(store, clock=FrozenClock(), algorithm=FixedWindow())
    long_key = "x" * 1_000_000
    first = await limiter.hit(long_key, "1/minute")
    again = await limiter.hit(long_key, "1/minute")
    other = await limiter.hit(long_key + "y", "1/minute", scope="s" * 1_000_000)
    assert (first.allowed, again.allowed, other.allowed) == (True, False, True)
    assert all(len(bucket.key) < 200 for call in store.calls for bucket in call)


async def test_a_key_that_grows_when_encoded_is_stored_as_a_digest_too() -> None:
    # Each of these characters is twelve bytes once it is percent-encoded.
    store = RelayStore()
    limiter = Limiter(store, clock=FrozenClock(), algorithm=FixedWindow())
    first = await limiter.hit("\N{GRINNING FACE}" * 128, "1/minute", scope="\N{ROCKET}" * 128)
    other = await limiter.hit("\N{WINKING FACE}" * 128, "1/minute", scope="\N{ROCKET}" * 128)
    again = await limiter.hit("\N{GRINNING FACE}" * 128, "1/minute", scope="\N{ROCKET}" * 128)
    assert (first.allowed, other.allowed, again.allowed) == (True, True, False)
    assert all(len(bucket.key) < 200 for call in store.calls for bucket in call)


async def test_a_short_key_that_looks_like_a_digest_is_a_different_bucket() -> None:
    store = RelayStore()
    limiter = Limiter(store, clock=FrozenClock(), algorithm=FixedWindow())
    await limiter.hit("x" * 1000, "1/minute")
    digest = store.calls[0][0].key.split(":")[2].rstrip("}")
    assert (await limiter.hit(digest, "1/minute")).allowed


async def test_a_key_that_is_not_a_string_is_refused_with_a_clear_message() -> None:
    limiter = Limiter(clock=FrozenClock())
    # cast: this is the mistake an untyped caller makes when passing a numeric id.
    with pytest.raises(TypeError, match=r"key must be a string, not int"):
        await limiter.hit(cast("str", 42), "5/minute")


def test_an_unknown_store_error_policy_fails_at_once() -> None:
    # cast: the value a typo would produce in code the type checker never saw.
    with pytest.raises(ValueError, match=r"'allow', 'deny' or 'raise'"):
        Limiter(on_store_error=cast("StoreErrorPolicy", "ignore"))


def test_an_async_observer_fails_at_once() -> None:
    # cast: async methods do not satisfy LimiterObserver, which is what this guards at runtime.
    with pytest.raises(TypeError, match=r"AsyncObserver\.on_decision is async"):
        Limiter(observers=[cast("LimiterObserver", AsyncObserver())])


@pytest.mark.parametrize(
    ("options", "message"),
    [
        # slowapi takes a strategy by name, and `headers_enabled=False`.
        ({"algorithm": "token-bucket"}, r"algorithm must be an algorithm, as TokenBucket\(\) is"),
        ({"header_style": False}, r"header_style must be a header style, or None for no headers"),
        ({"header_style": True}, r"header_style must be a header style, or None for no headers"),
        # The parentheses forgotten: a class has a `headers` to call, and no decision to give it.
        ({"header_style": XRateLimitHeaders}, r"header_style must be an instance, not a class"),
    ],
)
def test_an_option_of_the_wrong_kind_is_refused_when_the_limiter_is_made(
    options: dict[str, object], message: str
) -> None:
    # Taken, each of these fails every request that reaches a limit, with a 500.
    make = cast("Callable[..., Limiter]", Limiter)
    with pytest.raises(TypeError, match=message):
        make(**options)


def test_passing_a_class_where_an_instance_is_needed_fails_at_once() -> None:
    # The ignores below are deliberate: each call passes a class where an
    # instance belongs, to prove the runtime guard catches what untyped code can do.
    with pytest.raises(TypeError, match=r"TokenBucket\(\)"):
        Limiter(algorithm=TokenBucket)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError, match=r"MemoryStore\(\)"):
        Limiter(MemoryStore)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


class NotAStore:
    """Something with an `apply` that cannot be called."""

    apply = "to everything"


def test_a_store_that_cannot_count_fails_at_once() -> None:
    # A cache's store has no `apply`. Left to the first request, the missing method would be
    # a store error, and a store error lets the request through by default.
    with pytest.raises(TypeError, match=r"store must be a limiter's store.*TieredStore has no"):
        Limiter(TieredStore(MemoryStore()))  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError, match=r"fallback must be a limiter's store.*object has no"):
        Limiter(fallback=object())  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError, match=r"store must be a limiter's store.*NotAStore has no"):
        Limiter(NotAStore())  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


def test_a_limiter_reports_headers_in_the_default_style_unless_told_otherwise() -> None:
    assert Limiter().header_style == XRateLimitHeaders()
    assert Limiter(header_style=None).header_style is None


async def test_a_cost_no_rate_could_allow_is_turned_away_like_any_other_that_does_not_fit() -> None:
    # A number this large cannot even be a float. It must not break the store, because
    # a failing store lets requests through, and here the caller chose the number.
    limiter = Limiter(clock=FrozenClock(), algorithm=FixedWindow(), on_store_error="raise")
    huge = await limiter.hit("u", "3/minute", cost=10**400)
    assert not huge.allowed
    assert [(await limiter.hit("u", "3/minute")).allowed for _ in range(4)] == [True] * 3 + [False]


async def test_a_rate_that_stands_for_no_limit_turns_nobody_away() -> None:
    limiter = Limiter(clock=FrozenClock(), algorithm=FixedWindow())
    taken = [await limiter.hit("u", Rate(sys.maxsize, 60.0)) for _ in range(3)]
    assert [decision.remaining for decision in taken] == [sys.maxsize - n for n in (1, 2, 3)]


async def test_a_large_cost_that_a_rate_can_hold_is_counted_exactly() -> None:
    limiter = Limiter(clock=FrozenClock(), algorithm=FixedWindow())
    decision = await limiter.hit("u", Rate(2**50, 60.0), cost=2**40)
    assert (decision.allowed, decision.remaining) == (True, 2**50 - 2**40)


@pytest.mark.parametrize("cost", [1.5, "2", None, True])
async def test_a_cost_that_is_not_a_whole_number_is_the_callers_mistake(cost: object) -> None:
    # Raised to the caller whatever the policy for a failing store, because no store failed.
    limiter = Limiter(clock=FrozenClock(), on_store_error="allow")
    with pytest.raises(TypeError, match="cost must be a whole number"):
        await limiter.hit("u", "3/minute", cost=cast("int", cost))
