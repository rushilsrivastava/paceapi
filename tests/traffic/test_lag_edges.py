"""The timer that tells how late the event loop runs, at its edges."""

import pytest

from paceapi.traffic._lag import Lag
from paceapi.traffic.shed import LoadShedder
from tests.ratelimit.loops import Stepped, run, turns

CLASSES = {"anonymous": 0.5, "free": 0.8}


def test_a_loop_held_up_for_longer_than_idle_after_is_late_and_not_idle() -> None:
    # Finding 2. Held for longer than idle_after, the timer that runs first afterwards
    # takes the hold for nobody asking: the longer the loop is held, the less is shed.
    async def scenario(loop: Stepped) -> None:
        lag = Lag(every=0.1, idle_after=1.0)
        lag.read()
        loop.now += 0.1
        await turns()
        lag.read()  # a request, and then one step holds the loop for three seconds
        loop.now += 3.0
        await turns()  # the overdue timer runs before any request is looked at
        assert lag.read() == pytest.approx(2.9)

    run(scenario)


def test_a_shedder_sheds_after_a_long_hold_as_it_does_after_a_short_one() -> None:
    # Finding 2, through LoadShedder.
    def turned_away_after(seconds: float) -> bool:
        told: list[bool] = []

        async def scenario(loop: Stepped) -> None:
            shedder = LoadShedder(CLASSES, max_lag=0.25)
            assert shedder.admit("anonymous") is not None
            loop.now += 0.1
            await turns()
            assert shedder.admit("anonymous") is not None
            loop.now += seconds
            await turns()
            told.append(shedder.admit("anonymous") is None)

        run(scenario)
        return told[0]

    assert turned_away_after(0.5)
    assert turned_away_after(3.0)


def test_one_timer_runs_however_many_loops_have_asked() -> None:
    # Finding 5. Two loops alive at once: the app's, and one of a thread's own that reads
    # the load. Each time the first is come back to, another timer is set on it.
    lag = Lag(every=0.1)
    first, second = Stepped(), Stepped()

    async def ask() -> None:
        lag.read()

    async def a_tenth_of_a_second(loop: Stepped) -> None:
        lag.read()
        loop.now += 0.1
        await turns()

    try:
        for _ in range(5):
            first.run_until_complete(ask())
            second.run_until_complete(ask())
        first.run_until_complete(ask())
        before = lag.ticks
        first.run_until_complete(a_tenth_of_a_second(first))
        assert lag.ticks - before == 1
    finally:
        first.close()
        second.close()


def test_requests_of_a_class_that_is_never_shed_keep_the_lag_measured() -> None:
    # Finding 7. "It is measured only while requests come", and paying requests are requests.
    async def scenario(loop: Stepped) -> None:
        shedder = LoadShedder(CLASSES, max_lag=0.25)
        assert shedder.admit("anonymous") is not None
        for _ in range(30):  # three seconds of paying traffic, on a loop that keeps up
            loop.now += 0.1
            await turns()
            assert shedder.admit("paid") is not None
        loop.now += 0.4  # and then it is held up
        assert shedder.admit("anonymous") is None

    run(scenario)


def test_whoever_keeps_asking_is_told_when_the_loop_is_held_up() -> None:
    # L7, X1: an ask that is not noted. The timer then stops under whoever is asking,
    # and what it would have measured is lost.
    async def scenario(loop: Stepped) -> None:
        lag = Lag(every=0.1, idle_after=0.25)
        for _ in range(2):
            lag.read()
            loop.now += 0.1
            await turns()
        lag.read()  # asked for longer than idle_after by now, and a moment ago
        loop.now += 0.2  # held up: the timer was due a tenth of a second ago
        await turns()
        assert lag.read() == pytest.approx(0.1)

    run(scenario)


def test_what_was_seen_before_measuring_stopped_is_not_held_against_what_comes_after() -> None:
    # L5: starting again without forgetting how late the last tick was.
    async def scenario(loop: Stepped) -> None:
        lag = Lag(every=0.1, idle_after=0.25)
        lag.read()
        loop.now += 0.2
        await turns()  # a tenth of a second late, and noted
        loop.now += 0.1
        await turns()  # nobody has asked for a while: measuring stops
        loop.now += 5.0
        assert lag.read() == 0.0  # it starts again
        assert lag.read() == 0.0  # and the next to ask is not told of five seconds ago

    run(scenario)


def test_a_timer_that_runs_early_is_not_less_than_not_late() -> None:
    # L6: uvloop runs a timer up to a millisecond before it is due.
    async def scenario(loop: Stepped) -> None:
        lag = Lag(every=0.1)
        lag.read()
        loop.now += 0.08
        await turns()
        assert lag.ticks == 1
        assert lag.read() == 0.0

    run(scenario, early=0.02)


def test_left_alone_it_stops_after_a_second_and_measures_ten_times_a_second() -> None:
    # L11, L12: the defaults, which are what a shedder uses.
    async def scenario(loop: Stepped) -> None:
        lag = Lag()
        lag.read()
        for _ in range(30):
            loop.now += 0.1
            await turns()
        assert lag.ticks == 11  # ten that measured, and the one that found nobody asking

    run(scenario)


def test_measuring_goes_on_while_the_last_ask_is_no_older_than_idle_after() -> None:
    # L3: at exactly idle_after it is not yet idle. (Numbers a float holds exactly.)
    async def scenario(loop: Stepped) -> None:
        lag = Lag(every=0.125, idle_after=0.25)
        lag.read()
        for _ in range(4):
            loop.now += 0.125
            await turns()
        assert lag.ticks == 3  # the second, a quarter of a second after the ask, set a third

    run(scenario)


def test_a_loop_that_is_stopped_between_requests_reads_the_gaps_as_lag() -> None:
    # Not wanted, and not to be told from a loop that was held up: from inside, both are
    # a timer that ran late. The docs say that lag needs a loop that runs without pause,
    # and this pins what happens without one, so that it changes only on purpose.
    shedder = LoadShedder(CLASSES, max_lag=0.25)
    loop = Stepped()
    answered: list[bool] = []

    async def a_request() -> None:
        place = shedder.admit("anonymous")
        answered.append(place is not None)
        if place is not None:
            place.release()

    try:
        loop.run_until_complete(a_request())
        for _ in range(3):
            loop.now += 0.5  # nothing was running, and nothing was waiting
            loop.run_until_complete(a_request())
    finally:
        loop.close()
    assert answered == [True, False, False, False]
