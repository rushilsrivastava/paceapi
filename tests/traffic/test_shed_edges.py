"""The load shedder at its edges, and the error it answers with."""

import pytest

from paceapi.traffic.exceeded import Overloaded
from paceapi.traffic.shed import LoadShedder
from tests.ratelimit.loops import Stepped, run, turns

CLASSES = {"anonymous": 0.5, "free": 0.8}


def test_a_late_loop_is_load_when_nothing_is_in_flight() -> None:
    # S21: both measures given, and only the loop has anything to say.
    async def scenario(loop: Stepped) -> None:
        shedder = LoadShedder(CLASSES, max_in_flight=10, max_lag=0.2)
        assert shedder.load == 0.0
        loop.now += 0.1
        await turns()
        loop.now += 0.2
        assert shedder.in_flight == 0
        assert shedder.load == pytest.approx(0.5)
        assert shedder.admit("anonymous") is None

    run(scenario)


def test_load_is_more_than_one_when_more_is_in_flight_than_can_be_done() -> None:
    # S22.
    shedder = LoadShedder(CLASSES, max_in_flight=2)
    for _ in range(3):
        assert shedder.admit("paid") is not None  # never turned away, and counted
    assert shedder.load == pytest.approx(1.5)


def test_blocks_that_switch_it_off_can_be_nested_and_can_overlap() -> None:
    # S4, S5.
    shedder = LoadShedder(CLASSES, max_in_flight=1)
    on: list[bool] = []
    with shedder.disabled():
        with shedder.disabled():
            on.append(shedder.enabled)
        on.append(shedder.enabled)  # the outer block is not over
    on.append(shedder.enabled)
    first, second = shedder.disabled(), shedder.disabled()
    first.__enter__()
    second.__enter__()
    first.__exit__(None, None, None)
    on.append(shedder.enabled)  # the second is still open
    second.__exit__(None, None, None)
    on.append(shedder.enabled)
    assert on == [False, False, True, False, True]


def test_a_class_is_text_when_shedding_is_switched_off_as_well() -> None:
    # S11: a mistake that only shows once shedding is switched on is found too late.
    shedder = LoadShedder(CLASSES, max_in_flight=1, enabled=False)
    with pytest.raises(TypeError, match="A class must be text or None"):
        shedder.admit(7)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


def test_retry_after_is_whole_seconds_and_never_too_few() -> None:
    # E1, E2.
    error = Overloaded(LoadShedder(CLASSES, max_in_flight=1, retry_after=1.2))
    assert error.headers == {"Retry-After": "2"}
    assert error.detail == "The server is busy. Try again in 2 seconds."


def test_the_errors_own_retry_after_is_the_one_that_is_sent() -> None:
    # E5.
    error = Overloaded(LoadShedder(CLASSES, max_in_flight=1), headers={"Retry-After": "60"})
    assert error.headers == {"Retry-After": "1"}


def test_a_retry_after_of_the_callers_own_is_not_sent_beside_the_shedders() -> None:
    error = Overloaded(
        LoadShedder(CLASSES, max_in_flight=1), headers={"retry-after": "60", "X-Why": "busy"}
    )
    assert error.headers == {"X-Why": "busy", "Retry-After": "1"}


@pytest.mark.parametrize("given", ["10", 10.0, True])
def test_an_in_flight_of_the_wrong_kind_is_a_type_error(given: object) -> None:
    with pytest.raises(TypeError, match="in_flight must be a whole number"):
        LoadShedder(CLASSES, max_in_flight=given)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


def test_an_in_flight_of_nothing_is_a_value_error() -> None:
    with pytest.raises(ValueError, match="in_flight must be a whole number, at least 1"):
        LoadShedder(CLASSES, max_in_flight=0)
