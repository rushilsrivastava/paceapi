"""The helpers paceapi ships for other people's tests."""

import pytest

from paceapi.clock import Clock
from paceapi.testing import FrozenClock


def test_a_frozen_clock_only_moves_when_told_to() -> None:
    clock = FrozenClock(start=100.0)
    assert clock.now() == 100.0
    clock.advance(2.5)
    assert clock.now() == 102.5
    assert FrozenClock().now() == 0.0


def test_a_frozen_clock_cannot_go_backwards() -> None:
    with pytest.raises(ValueError, match="backwards"):
        FrozenClock().advance(-1.0)


def _read(clock: Clock) -> float:
    return clock.now()


def test_a_frozen_clock_can_stand_in_wherever_a_clock_is_wanted() -> None:
    assert _read(FrozenClock(start=5.0)) == 5.0
