"""Rates: how much is allowed, over how long."""

import math
import sys
import time
from collections.abc import Callable
from typing import cast

import pytest

from paceapi.errors import InvalidRateError, PaceError
from paceapi.rates import DAY, HOUR, MINUTE, SECOND, Rate, as_rate


def test_rate_holds_a_limit_and_a_period_in_seconds() -> None:
    assert Rate(100, MINUTE) == Rate(100, 60.0)
    assert str(Rate(100, MINUTE)) == "100/60s"
    assert str(Rate(1, 0.5)) == "1/0.5s"
    assert str(Rate(1, 2_592_001.0)) == "1/2592001s"  # long periods keep every digit


def test_the_unit_constants_are_seconds() -> None:
    assert (SECOND, MINUTE, HOUR, DAY) == (1.0, 60.0, 3600.0, 86400.0)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("100/minute", Rate(100, 60.0)),
        ("5 per second", Rate(5, 1.0)),
        ("10/30 seconds", Rate(10, 30.0)),
        ("1000/Hour", Rate(1000, 3600.0)),
        ("2/1.5 hours", Rate(2, 5400.0)),
        ("  7 / day ", Rate(7, 86400.0)),
    ],
)
def test_parse_reads_the_documented_forms(text: str, expected: Rate) -> None:
    assert Rate.parse(text) == expected


@pytest.mark.parametrize(
    "text",
    ["", "fast", "0/minute", "-1/second", "10/fortnight", "10/0 seconds", "1.5/second"],
)
def test_parse_rejects_anything_else_and_says_what_to_write(text: str) -> None:
    with pytest.raises(InvalidRateError, match="100/minute"):
        Rate.parse(text)


@pytest.mark.parametrize(
    ("limit", "period"),
    [(0, 1.0), (-1, 1.0), (True, 1.0), (1, 0.0), (1, -5.0), (1, math.inf), (1, math.nan)],
)
def test_a_rate_must_be_a_positive_whole_limit_over_a_positive_finite_period(
    limit: int, period: float
) -> None:
    with pytest.raises(InvalidRateError):
        Rate(limit, period)


def test_invalid_rate_error_is_both_a_pace_error_and_a_value_error() -> None:
    assert issubclass(InvalidRateError, PaceError)
    assert issubclass(InvalidRateError, ValueError)


def test_as_rate_passes_rates_through_and_parses_strings() -> None:
    rate = Rate(3, 10.0)
    assert as_rate(rate) is rate
    assert as_rate("3/10 seconds") == rate


def test_a_period_given_as_a_word_says_what_to_write_instead() -> None:
    # cast: the mistake an untyped caller makes, which the type checker would have caught.
    with pytest.raises(InvalidRateError, match=r"MINUTE.*'5/minute'"):
        Rate(5, cast("float", "minute"))


def test_parsing_a_long_malformed_rate_does_not_take_long() -> None:
    malformed = "1/" + " " * 20_000 + "x"
    started = time.perf_counter()
    with pytest.raises(InvalidRateError):
        Rate.parse(malformed)
    # The time must grow in step with the length. It used to grow with its square,
    # which took seconds here; half a second leaves room for a slow machine.
    assert time.perf_counter() - started < 0.5


@pytest.mark.parametrize(
    "text",
    ["10/ 30seconds", "10 /30 seconds", "5   per   2   minutes", "3 PER day", "8/1.25hours"],
)
def test_spacing_inside_a_rate_is_flexible(text: str) -> None:
    assert Rate.parse(text).limit == int(text.split(maxsplit=1)[0].split("/", maxsplit=1)[0])


MOST = 2**63 - 1
"""The largest limit a rate can have: what a signed 64-bit integer holds."""


def test_the_largest_limit_is_what_sixty_four_bits_hold() -> None:
    assert Rate(MOST, MINUTE).limit == MOST
    assert Rate.parse(f"{MOST}/minute") == Rate(MOST, MINUTE)


def test_a_rate_that_stands_for_no_limit_at_all_is_still_a_rate() -> None:
    # As people write "as much as you like": a plan's rate, returned by a dependency.
    assert Rate(sys.maxsize, MINUTE).limit == sys.maxsize
    assert Rate.parse("1000000000000000000/day").limit == 10**18


@pytest.mark.parametrize(
    "rate",
    [
        lambda: Rate(MOST + 1, MINUTE),
        lambda: Rate(10**400, MINUTE),  # every request would fail inside the store
        lambda: Rate.parse(f"{MOST + 1}/minute"),
        lambda: Rate.parse("9" * 5000 + "/minute"),  # longer than Python reads as a number
    ],
)
def test_a_limit_too_large_to_count_is_refused(rate: Callable[[], Rate]) -> None:
    with pytest.raises(InvalidRateError, match="at most 9,223,372,036,854,775,807"):
        rate()


def test_a_limit_written_with_zeros_before_it_is_the_number_it_says() -> None:
    assert Rate.parse("0" * 30 + "100/minute") == Rate(100, MINUTE)


@pytest.mark.parametrize(
    ("text", "seconds"),
    [
        ("100/1.1 hours", 3960.0),  # and not 3960.0000000000005
        ("5/1.1 minutes", 66.0),
        ("1/0.1 seconds", 0.1),
        ("1/2.5 days", 216000.0),
        ("1/007.50 seconds", 7.5),
    ],
)
def test_a_period_with_a_fraction_is_as_many_seconds_as_it_says(text: str, seconds: float) -> None:
    assert Rate.parse(text).period == seconds


@pytest.mark.parametrize("count", ["9" * 400, "9" * 5000, "0." + "0" * 400 + "1"])
def test_a_period_that_is_no_number_of_seconds_is_refused(count: str) -> None:
    with pytest.raises(InvalidRateError):
        Rate.parse(f"1/{count} seconds")


@pytest.mark.parametrize("text", ["5/min", "5/m", "100/month", "5/minute;100/hour"])
def test_a_rate_that_cannot_be_read_is_told_which_units_there_are(text: str) -> None:
    # "5/min" is nearly right, and the answer has to say what right is.
    with pytest.raises(InvalidRateError, match="The units are second, minute, hour and day"):
        Rate.parse(text)
