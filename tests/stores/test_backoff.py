"""How long a store waits before it tries a lost compare-and-swap again."""

from paceapi.stores._common import longest_pause


def test_the_pause_after_a_lost_race_doubles_from_2_ms_and_stops_at_64() -> None:
    pauses = [longest_pause(lost) for lost in range(1, 9)]
    assert pauses == [0.002, 0.004, 0.008, 0.016, 0.032, 0.064, 0.064, 0.064]
    # A forced charge keeps trying for as long as its caller waits.
    assert longest_pause(100_000) == 0.064
