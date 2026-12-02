"""Switching a limiter off and on again, in blocks that may overlap."""

from typing import TYPE_CHECKING, cast

import pytest

from paceapi import Limiter

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = pytest.mark.anyio


def limiting(limiter: Limiter) -> bool:
    """Whether a limiter is limiting, asked afresh each time."""
    return limiter.enabled


async def test_a_limiter_switched_off_in_blocks_that_overlap_comes_back_on() -> None:
    # Two tests' fixtures on one limiter, or two tasks: the first to open is not always
    # the last to close. Restoring what each found would leave the limiter limiting
    # inside the second block, and off for good after it.
    limiter = Limiter()
    first, second = limiter.disabled(), limiter.disabled()
    first.__enter__()
    second.__enter__()
    first.__exit__(None, None, None)
    assert not limiting(limiter)  # the second block is still open
    assert (await limiter.hit("user:1", "1/minute")).allowed
    assert (await limiter.hit("user:1", "1/minute")).allowed
    second.__exit__(None, None, None)
    assert limiting(limiter)
    assert (await limiter.hit("user:1", "1/minute")).allowed
    assert not (await limiter.hit("user:1", "1/minute")).allowed


def test_a_limiter_that_was_off_is_still_off_after_a_block() -> None:
    limiter = Limiter(enabled=False)
    with limiter.disabled():
        assert not limiting(limiter)
    assert not limiting(limiter)


def test_switching_a_limiter_inside_a_block_takes_effect_when_the_block_is_over() -> None:
    limiter = Limiter()
    with limiter.disabled():
        limiter.enabled = False
        assert not limiting(limiter)
        limiter.enabled = True
        assert not limiting(limiter)  # the block is what keeps it off
    assert limiting(limiter)
    with limiter.disabled():
        limiter.enabled = False
    assert not limiting(limiter)


def test_a_block_that_fails_switches_the_limiter_back_on() -> None:
    limiter = Limiter()
    with pytest.raises(RuntimeError), limiter.disabled():
        raise RuntimeError
    assert limiting(limiter)


@pytest.mark.parametrize("given", ["no", 0, None])
def test_a_switch_is_true_or_false_and_nothing_else(given: object) -> None:
    # Out of a setting, "no" is text that counts as true, and a setting that is missing
    # is a None that counts as false: limits left on, or off, with nobody having said so.
    make = cast("Callable[..., Limiter]", Limiter)
    with pytest.raises(TypeError, match="enabled must be True or False"):
        make(enabled=given)
    limiter = Limiter()
    with pytest.raises(TypeError, match="enabled must be True or False"):
        setattr(limiter, "enabled", given)  # noqa: B010 - a value no type checker would pass
    assert limiting(limiter)
