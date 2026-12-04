"""So long to answer, and no longer: a deadline, before anything of the web."""

import pytest

from paceapi.traffic.deadline import Deadline


def test_a_deadline_says_what_it_was_given() -> None:
    deadline = Deadline(2.5)
    assert deadline.seconds == 2.5
    assert deadline.enabled
    assert repr(deadline) == "Deadline(2.5)"
    assert repr(Deadline(30)) == "Deadline(30)"


def test_a_deadline_can_be_switched_off_and_back() -> None:
    deadline = Deadline(1)
    on = [deadline.enabled]
    with deadline.disabled():
        on.append(deadline.enabled)
        with deadline.disabled():
            on.append(deadline.enabled)
        on.append(deadline.enabled)
    on.append(deadline.enabled)
    assert on == [True, False, False, False, True]
    off = Deadline(1, enabled=False)
    assert not off.enabled
    with off.disabled():
        pass
    assert not off.enabled  # as it was before


@pytest.mark.parametrize(
    ("args", "options", "message"),
    [
        ((0,), {}, "seconds must be a number of seconds, more than zero and finite"),
        ((-1,), {}, "seconds must be a number of seconds, more than zero and finite"),
        ((float("inf"),), {}, "seconds must be a number of seconds, more than zero and finite"),
        ((float("nan"),), {}, "seconds must be a number of seconds, more than zero and finite"),
        (("5",), {}, "seconds must be a number of seconds, more than zero and finite"),
        ((True,), {}, "seconds must be a number of seconds, more than zero and finite"),
        ((1,), {"enabled": 1}, "enabled must be True or False"),
    ],
)
def test_options_that_make_no_sense_are_refused(
    args: tuple[object, ...], options: dict[str, object], message: str
) -> None:
    with pytest.raises((TypeError, ValueError), match=message):
        Deadline(*args, **options)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]


def test_a_deadline_is_switched_with_true_or_false_and_nothing_else() -> None:
    deadline = Deadline(1)
    deadline.enabled = False
    assert not deadline.enabled
    with pytest.raises(TypeError, match="enabled must be True or False"):
        deadline.enabled = "yes"  # type: ignore[assignment]  # pyright: ignore[reportAttributeAccessIssue]  # ty: ignore[invalid-assignment]
    assert not deadline.enabled
