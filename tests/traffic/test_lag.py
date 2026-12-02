"""How late the event loop is running: the measure load shedding goes by.

On a loop whose clock the test moves by hand, so that nothing here depends on how busy
the machine is.
"""

import threading

import pytest

from paceapi.traffic._lag import Lag
from tests.ratelimit.loops import Stepped, run, turns


def test_a_loop_that_keeps_up_is_not_late() -> None:
    async def scenario(loop: Stepped) -> None:
        lag = Lag(every=0.1)
        assert lag.read() == 0.0  # nothing has been measured yet
        for _ in range(3):
            loop.now += 0.1
            await turns()  # the timer runs when it is due
            assert lag.read() == pytest.approx(0.0)
        assert lag.ticks == 3

    run(scenario)


def test_a_loop_that_was_held_up_is_as_late_as_it_was_held() -> None:
    async def scenario(loop: Stepped) -> None:
        lag = Lag(every=0.1)
        lag.read()
        loop.now += 0.1
        await turns()
        loop.now += 0.35  # something held the loop: the timer was due a quarter second ago
        # Read before that timer has had its turn: what is overdue counts already.
        assert lag.read() == pytest.approx(0.25)
        await turns()  # it has run now, and noted how late it was
        assert lag.read() == pytest.approx(0.25)
        loop.now += 0.1
        await turns()
        assert lag.read() == pytest.approx(0.0)  # over as soon as the loop keeps up again

    run(scenario)


def test_nothing_is_measured_when_nobody_asks() -> None:
    async def scenario(loop: Stepped) -> None:
        lag = Lag(every=0.1, idle_after=0.25)
        lag.read()
        for _ in range(3):
            loop.now += 0.1
            await turns()
        assert lag.ticks == 3  # the third found that nobody had asked for a while
        loop.now += 5.0
        await turns()
        assert lag.ticks == 3  # and set no timer: none is left for an app nobody calls
        assert lag.read() == 0.0  # what it last saw is not held against the present
        loop.now += 0.1
        await turns()
        assert lag.ticks == 4  # asked again, it measures again

    run(scenario)


def test_whoever_keeps_asking_keeps_it_measuring() -> None:
    async def scenario(loop: Stepped) -> None:
        lag = Lag(every=0.1, idle_after=0.25)
        for _ in range(6):
            lag.read()
            loop.now += 0.1
            await turns()
        assert lag.ticks == 6

    run(scenario)


def test_each_loop_is_measured_for_itself() -> None:
    lag = Lag(every=0.1)

    async def scenario(loop: Stepped) -> None:
        assert lag.read() == 0.0  # a loop it has not seen: nothing is known of it yet
        loop.now += 0.4
        assert lag.read() == pytest.approx(0.3)
        await turns()

    run(scenario)
    assert lag.ticks == 1
    run(scenario)  # another loop: what the first one saw says nothing about this one
    assert lag.ticks == 2


def test_read_from_another_thread_it_is_what_the_loop_being_measured_would_say() -> None:
    # A metrics exporter reads a shedder's load from a thread of its own. Told nothing
    # there, a dashboard shows a process at rest while it turns requests away for lag.
    async def scenario(loop: Stepped) -> None:
        lag = Lag(every=0.1)
        lag.read()
        loop.now += 0.1
        await turns()
        loop.now += 0.35  # the loop is held up, as it is while the thread below reads

        def from_a_thread() -> float:
            seen: list[float] = []
            reader = threading.Thread(target=lambda: seen.append(lag.read()))
            reader.start()
            reader.join()
            return seen[0]

        assert from_a_thread() == pytest.approx(0.25)
        # And a reading from a thread is nobody asking. With nothing but an exporter
        # reading for a second and a half, the timer is not kept going.
        for _ in range(15):
            loop.now += 0.1
            await turns()
            from_a_thread()
        stopped_at = lag.ticks
        loop.now += 0.1
        await turns()
        assert lag.ticks == stopped_at
        assert from_a_thread() == 0.0

    run(scenario)


def test_a_loop_that_has_stopped_is_not_late_however_long_ago_it_stopped() -> None:
    # A test client that runs one request on a loop and closes it leaves the timer due
    # for ever. Read from a thread afterwards, that looked like a loop held up for as
    # long as the process had been idle since, and a shedder turned requests away for it.
    lag = Lag(every=0.1)

    async def scenario(loop: Stepped) -> None:
        lag.read()
        loop.now += 0.1
        await turns()
        loop.now += 0.35  # overdue when the loop stops, and never to run

    run(scenario)
    assert lag.read() == 0.0


def test_a_reading_from_a_thread_keeps_what_the_loop_last_measured() -> None:
    async def scenario(loop: Stepped) -> None:
        lag = Lag(every=0.1)
        lag.read()
        loop.now += 0.1
        await turns()
        loop.now += 0.35
        await turns()  # the overdue timer has run, noted how late it was, and set the next
        seen: list[float] = []
        reader = threading.Thread(target=lambda: seen.append(lag.read()))
        reader.start()
        reader.join()
        # The next timer is not due yet, so nothing is overdue: this is what was measured.
        assert seen == [pytest.approx(0.25)]

    run(scenario)


def test_where_no_loop_is_running_there_is_none_to_be_late() -> None:
    # As when something that is not async reads a shedder's load, for a metric.
    lag = Lag()
    assert lag.read() == 0.0
    assert lag.ticks == 0
