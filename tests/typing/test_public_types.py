"""Static expectations about the public API, enforced by pyright and mypy."""

from typing import TYPE_CHECKING, assert_type

import paceapi
from paceapi import MINUTE, SECOND, Decision, Limiter, Rate
from paceapi.stores.limiting import Algorithm, State


def test_version_is_a_str() -> None:
    assert_type(paceapi.__version__, str)


def test_rates_and_decisions_have_the_documented_types() -> None:
    rate = Rate.parse("1/second")
    assert_type(rate, Rate)
    decision = Decision(allowed=True, rate=rate, remaining=0, reset_after=0.0, retry_after=0.0)
    assert_type(decision.limit, int)
    assert_type(MINUTE, float)
    assert_type(SECOND, float)


class NamedAlgorithm:
    """An algorithm whose name is chosen per instance, as a third party might write."""

    def __init__(self, name: str) -> None:
        self.name = name

    def step(
        self, state: State | None, rate: Rate, now: float, cost: int, *, force: bool
    ) -> tuple[State, Decision]:
        raise NotImplementedError


def _name_of(algorithm: Algorithm) -> str:
    return algorithm.name


def test_an_algorithm_may_choose_its_name_per_instance() -> None:
    assert _name_of(NamedAlgorithm("custom")) == "custom"


async def check_returns_a_decision(limiter: Limiter) -> None:
    assert_type(await limiter.check("k", "1/second", Rate(5, MINUTE)), Decision)


if TYPE_CHECKING:
    # Calls the type checkers must reject. Each ignore is itself checked, so if
    # one of these calls ever becomes valid, type-checking fails here.
    Rate("5", MINUTE)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]
    Limiter(on_store_error="ignore")  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]
