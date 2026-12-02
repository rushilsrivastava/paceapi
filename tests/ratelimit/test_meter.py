"""A meter: one caller's allowance, counted against as the work goes on."""

from typing import cast

import pytest

from paceapi import FixedWindow, Limiter, Meter, Rate
from paceapi.ratelimit._peek import look
from paceapi.testing import FrozenClock

pytestmark = pytest.mark.anyio

PER_MINUTE = Rate(3, 60.0)


def new_meter(*, key: str | None = "user:1") -> tuple[Meter, Limiter]:
    limiter = Limiter(clock=FrozenClock(), algorithm=FixedWindow())
    return Meter(limiter, key, [PER_MINUTE], scope="chat"), limiter


async def test_taking_counts_only_what_fits() -> None:
    meter, _ = new_meter()
    taken = [await meter.hit() for _ in range(5)]
    assert [decision.allowed for decision in taken] == [True, True, True, False, False]
    assert [decision.remaining for decision in taken] == [2, 1, 0, 0, 0]


async def test_taking_more_than_one_at_a_time() -> None:
    meter, _ = new_meter()
    assert (await meter.hit(2)).remaining == 1
    assert not (await meter.hit(2)).allowed  # two do not fit, and are not counted
    assert (await meter.hit(1)).allowed


async def test_charging_counts_whatever_the_balance() -> None:
    meter, limiter = new_meter()
    first = await meter.charge(2)
    second = await meter.charge(2)  # one more than is left
    assert (first.allowed, first.remaining) == (True, 1)
    assert (second.allowed, second.remaining) == (False, 0)
    # It was counted all the same: the caller is out, where two of three would leave one.
    assert not (await look(limiter, "user:1", [PER_MINUTE], scope="chat")).decision.allowed


async def test_a_meter_counts_in_its_own_scope_and_for_its_own_caller() -> None:
    meter, limiter = new_meter()
    await meter.charge(3)
    assert (await limiter.hit("user:1", PER_MINUTE, scope="search")).allowed
    assert (await limiter.hit("user:2", PER_MINUTE, scope="chat")).allowed
    assert not (await limiter.hit("user:1", PER_MINUTE, scope="chat")).allowed


async def test_a_meter_for_nobody_counts_nothing() -> None:
    # What a limit with on_missing_key="skip" hands to a request with no key.
    meter, _ = new_meter(key=None)
    assert [(await meter.hit()).allowed for _ in range(5)] == [True] * 5
    charged = await meter.charge(1000)
    assert (charged.allowed, charged.remaining) == (True, 3)


@pytest.mark.parametrize("cost", [1.5, "2", None, True])
async def test_a_cost_that_is_not_a_whole_number_is_the_callers_mistake(cost: object) -> None:
    meter, _ = new_meter()
    with pytest.raises(TypeError, match="cost must be a whole number"):
        await meter.charge(cast("int", cost))
    with pytest.raises(TypeError, match="cost must be a whole number"):
        await meter.hit(cast("int", cost))


async def test_a_negative_cost_is_refused_and_zero_only_looks() -> None:
    meter, _ = new_meter()
    with pytest.raises(ValueError, match="must not be negative"):
        await meter.charge(-1)
    assert (await meter.charge(0)).remaining == 3
    assert (await meter.hit(0)).remaining == 3


async def test_one_rate_can_be_given_by_itself() -> None:
    limiter = Limiter(clock=FrozenClock(), algorithm=FixedWindow())
    meter = Meter(limiter, "user:1", "2/minute")
    assert [(await meter.hit()).allowed for _ in range(3)] == [True, True, False]


def test_a_meter_needs_a_rate() -> None:
    limiter = Limiter(clock=FrozenClock(), algorithm=FixedWindow())
    with pytest.raises(TypeError, match="Meter needs at least one rate"):
        Meter(limiter, "user:1", [])


def test_a_meter_says_what_it_counts() -> None:
    meter, _ = new_meter()
    assert repr(meter) == "Meter(key='user:1', rates=('3/60s',), scope='chat')"


async def test_a_meter_with_no_scope_counts_where_a_hit_with_none_does() -> None:
    limiter = Limiter(clock=FrozenClock(), algorithm=FixedWindow())
    meter = Meter(limiter, "user:1", "2/minute")
    assert (await meter.hit()).remaining == 1
    assert (await limiter.hit("user:1", "2/minute")).remaining == 0
    assert repr(meter) == "Meter(key='user:1', rates=('2/60s',), scope=None)"
    with pytest.raises(ValueError, match="scope must not be empty"):
        Meter(limiter, "user:1", "2/minute", scope="")
