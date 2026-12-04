"""Turning away what matters least when there is more to do than can be done."""

import pytest

from paceapi.traffic.shed import LoadShedder
from tests.ratelimit.loops import Stepped, run, turns

pytestmark = pytest.mark.anyio

CLASSES = {"anonymous": 0.5, "free": 0.8}
NO_CLASSES: dict[str, float] = {}


async def test_the_class_that_matters_least_is_turned_away_first() -> None:
    shedder = LoadShedder(CLASSES, max_in_flight=10)
    admitted = [shedder.admit("paid") for _ in range(4)]
    assert all(admitted)
    assert shedder.load == pytest.approx(0.4)
    assert shedder.admit("anonymous") is not None  # five in flight now: half of what it can do
    assert shedder.load == pytest.approx(0.5)
    assert shedder.admit("anonymous") is None  # at half, the anonymous are turned away
    assert shedder.admit("free") is not None
    assert shedder.admit("free") is not None
    assert shedder.admit("free") is not None  # eight in flight
    assert shedder.admit("free") is None  # at four fifths, so are the free
    assert shedder.admit("paid") is not None  # and whoever is not named, never


async def test_a_request_that_is_over_makes_room() -> None:
    shedder = LoadShedder(CLASSES, max_in_flight=2)
    first = shedder.admit("anonymous")
    assert first is not None
    assert shedder.in_flight == 1
    assert shedder.admit("anonymous") is None
    first.release()
    first.release()  # let go twice, counted once
    assert shedder.in_flight == 0
    assert shedder.admit("anonymous") is not None
    assert shedder.admit(None) is not None  # a request of no class is of a class not named


def test_a_loop_that_runs_late_is_load_as_well() -> None:
    async def scenario(loop: Stepped) -> None:
        shedder = LoadShedder(CLASSES, max_lag=0.2)
        assert shedder.admit("anonymous") is not None  # nothing has been measured yet
        loop.now += 0.1
        await turns()
        loop.now += 0.2  # held up: the timer was due a tenth of a second ago
        assert shedder.load == pytest.approx(0.5)
        assert shedder.admit("anonymous") is None
        assert shedder.admit("free") is not None
        loop.now += 0.06  # and later still
        assert shedder.load == pytest.approx(0.8)
        assert shedder.admit("free") is None
        assert shedder.admit("paid") is not None
        await turns()
        loop.now += 0.1
        await turns()  # the loop keeps up again
        assert shedder.load == pytest.approx(0.0)
        assert shedder.admit("anonymous") is not None

    run(scenario)


def test_load_is_the_greater_of_the_two_measures() -> None:
    async def scenario(loop: Stepped) -> None:
        shedder = LoadShedder(CLASSES, max_in_flight=10, max_lag=1.0)
        for _ in range(3):
            assert shedder.admit("paid") is not None
        assert shedder.load == pytest.approx(0.3)  # three of ten, and a loop that keeps up
        loop.now += 0.1
        await turns()
        loop.now += 0.7  # six tenths of a second late: more than three tenths of the places
        assert shedder.load == pytest.approx(0.6)
        assert shedder.admit("anonymous") is None

    run(scenario)


async def test_lag_is_not_measured_unless_it_is_asked_to_be() -> None:
    shedder = LoadShedder(CLASSES, max_in_flight=10)
    shedder.admit("anonymous")
    assert vars(shedder)["_lag"] is None  # no timer is ever set


async def test_switched_off_nobody_is_turned_away_and_nothing_is_counted() -> None:
    shedder = LoadShedder(CLASSES, max_in_flight=1)
    on = [shedder.enabled]
    held = shedder.admit("paid")
    assert held is not None
    assert shedder.admit("anonymous") is None
    with shedder.disabled():
        on.append(shedder.enabled)
        free = shedder.admit("anonymous")
        assert free is not None
        assert shedder.in_flight == 1
    on.append(shedder.enabled)
    assert on == [True, False, True]
    free.release()  # which held nothing
    assert shedder.in_flight == 1
    off = LoadShedder(CLASSES, max_in_flight=1, enabled=False)
    assert off.admit("anonymous") is not None
    assert off.admit("anonymous") is not None
    off.enabled = True
    assert off.admit("anonymous") is not None  # nothing was counted while it was off
    assert off.admit("anonymous") is None
    with pytest.raises(TypeError, match="enabled must be True or False"):
        off.enabled = "no"  # type: ignore[assignment]  # pyright: ignore[reportAttributeAccessIssue]  # ty: ignore[invalid-assignment]


def test_a_shedder_says_what_it_was_given() -> None:
    shedder = LoadShedder(CLASSES, max_in_flight=200, max_lag=0.25, retry_after=5)
    assert shedder.retry_after == 5.0
    assert (
        repr(shedder)
        == "LoadShedder({'anonymous': 0.5, 'free': 0.8}, max_in_flight=200, max_lag=0.25)"
    )
    assert (
        repr(LoadShedder({"anonymous": 1}, max_lag=0.5))
        == "LoadShedder({'anonymous': 1.0}, max_lag=0.5)"
    )


@pytest.mark.parametrize(
    ("args", "options", "message"),
    [
        ((CLASSES,), {}, "Give max_in_flight, max_lag or both"),
        ((NO_CLASSES,), {"max_in_flight": 10}, "priorities must name at least one class"),
        ((["anonymous"],), {"max_in_flight": 10}, "priorities must be a mapping of a class's name"),
        (({"anonymous": 0},), {"max_in_flight": 10}, "more than 0 and no more than 1"),
        (({"anonymous": 1.5},), {"max_in_flight": 10}, "more than 0 and no more than 1"),
        (({"anonymous": "half"},), {"max_in_flight": 10}, "more than 0 and no more than 1"),
        (({"anonymous": True},), {"max_in_flight": 10}, "more than 0 and no more than 1"),
        (({1: 0.5},), {"max_in_flight": 10}, "priorities must be a mapping of a class's name"),
        ((CLASSES,), {"max_in_flight": 0}, "max_in_flight must be a whole number, at least 1"),
        ((CLASSES,), {"max_in_flight": 1.5}, "max_in_flight must be a whole number, at least 1"),
        ((CLASSES,), {"max_in_flight": True}, "max_in_flight must be a whole number, at least 1"),
        (
            (CLASSES,),
            {"max_lag": 0},
            "max_lag must be a number of seconds, more than zero and finite",
        ),
        (
            (CLASSES,),
            {"max_lag": float("inf")},
            "max_lag must be a number of seconds, more than zero",
        ),
        ((CLASSES,), {"max_lag": "1"}, "max_lag must be a number of seconds, more than zero"),
        ((CLASSES,), {"max_lag": 1, "retry_after": 0}, "retry_after must be a number of seconds"),
        ((CLASSES,), {"max_lag": 1, "enabled": "yes"}, "enabled must be True or False"),
    ],
)
def test_options_that_make_no_sense_are_refused(
    args: tuple[object, ...], options: dict[str, object], message: str
) -> None:
    with pytest.raises((TypeError, ValueError), match=message):
        LoadShedder(*args, **options)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


async def test_a_class_is_text() -> None:
    shedder = LoadShedder(CLASSES, max_in_flight=1)
    with pytest.raises(TypeError, match="A class must be text or None"):
        shedder.admit(7)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
