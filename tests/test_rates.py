"""Rates: how much is allowed, over how long."""

import math
import time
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
