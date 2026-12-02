"""Cache keys made from a function's arguments."""

import dataclasses
import datetime as dt
import enum
import inspect
import uuid
from decimal import Decimal
from typing import TYPE_CHECKING, cast

import pytest
from hypothesis import given
from hypothesis import strategies as st

from paceapi.cache._keys import arguments, encoded

if TYPE_CHECKING:
    from collections.abc import Sequence


def key(value: object) -> str:
    return encoded(value, what="the argument 'x'")


class Color(enum.Enum):
    RED = 1
    GREEN = 2


class Level(enum.IntEnum):
    LOW = 1


class Word(enum.StrEnum):
    ONE = "1"


class May(enum.IntFlag):
    READ = 1
    WRITE = 2


@dataclasses.dataclass(frozen=True)
class Page:
    number: int
    size: int = 20


@dataclasses.dataclass(frozen=True)
class Other:
    number: int
    size: int = 20


MOMENT = dt.datetime(2026, 12, 1, 9, 30, tzinfo=dt.UTC)

DIFFERENT: list[tuple[object, object]] = [
    (1, "1"),
    (1, 1.0),
    (1, True),
    (0, False),
    (0, None),
    ("", None),
    ("", b""),
    ("a", b"a"),
    (1, Decimal(1)),
    (Decimal("1.0"), 1.0),
    ((1, 2), [1, 2]),
    ((1, 2), (2, 1)),
    ((1, 2), (12,)),
    (("ab", "c"), ("a", "bc")),
    (("a", ("b",)), (("a", "b"),)),
    ((), None),
    ((), []),
    ([], {}),
    (set(), {}),
    ({"a": 1}, {"a": 2}),
    ({"a": 1}, {"b": 1}),
    ({"a": 1, "b": 2}, {"a": 1}),
    ({1: "a"}, {"1": "a"}),
    ({1, 2}, [1, 2]),
    (Color.RED, 1),
    (Color.RED, Color.GREEN),
    (Level.LOW, 1),
    (Level.LOW, Color.RED),
    (May(8), May(16)),  # neither has a name
    (May(0), May(8)),
    (May.READ, May.READ | May.WRITE),
    (May.READ, Level.LOW),
    (Word.ONE, "1"),
    (Page(1), Other(1)),
    (Page(1), Page(2)),
    (Page(1), {"number": 1, "size": 20}),
    (MOMENT, MOMENT.date()),
    (MOMENT, MOMENT.isoformat()),
    (MOMENT, MOMENT.replace(tzinfo=None)),
    (MOMENT.time(), MOMENT.isoformat()),
    (dt.timedelta(seconds=1), 1),
    (dt.timedelta(seconds=1), dt.timedelta(microseconds=1)),
    (uuid.UUID(int=1), uuid.UUID(int=2)),
    (uuid.UUID(int=1), "00000000-0000-0000-0000-000000000001"),
    ("i1", 1),
    ("1:i1", [1]),
]


@pytest.mark.parametrize(("one", "other"), DIFFERENT, ids=repr)
def test_two_values_that_differ_never_share_a_key(one: object, other: object) -> None:
    assert key(one) != key(other)


SAME: list[tuple[object, object]] = [
    ({1, 2, 3}, {3, 2, 1}),
    ({1, 2}, frozenset({2, 1})),
    ({0, 8}, {8, 0}),  # which Python keeps in the order they went in
    (May.READ | May.WRITE, May.WRITE | May.READ),
    ({"a": 1, "b": 2}, {"b": 2, "a": 1}),
    (0.0, -0.0),
    (Page(1), Page(1, 20)),
    (dt.timedelta(seconds=60), dt.timedelta(minutes=1)),
    ("é", "é"),
]


@pytest.mark.parametrize(("one", "other"), SAME, ids=repr)
def test_two_values_that_are_the_same_share_a_key(one: object, other: object) -> None:
    assert key(one) == key(other)


def test_a_key_is_written_as_its_kind_its_length_and_itself() -> None:
    assert key(None) == "n0-"
    assert key(True) == "b1-1"  # noqa: FBT003 - the value under test
    assert key(-42) == "i3--42"
    assert key(1.5) == "f3-1.5"
    assert key("a-b") == "s3-a-b"
    assert key(b"\x00\xff") == "y4-00ff"
    assert key((1, "a")) == "(8-i1-1s1-a"
    assert key([1.5]) == "[6-f3-1.5"
    assert key({2, 1}) == "{8-i1-1i1-2"
    assert key({"b": 1, "a": 2}) == "<16-s1-ai1-2s1-bi1-1"
    assert key(Color.RED) == "e35-s27-tests.cache.test_keys.Colori1-1"


class Session:
    """Something a function is handed that says nothing about what was asked for."""


REFUSED: list[object] = [
    Session(),
    [Session()],
    {"db": Session()},
    {Session(): 1},
    (1, (2, Session())),
    float("nan"),
    Decimal("NaN"),
    Decimal("sNaN"),
    Page,
    bytearray(b"a"),
    object(),
    lambda: None,
]


@pytest.mark.parametrize("value", REFUSED, ids=lambda value: type(value).__name__)
def test_what_cannot_be_part_of_a_key_is_refused_by_name_and_never_shown(value: object) -> None:
    with pytest.raises(TypeError) as refused:
        encoded(value, what="the argument 'db'")
    message = str(refused.value)
    assert message.startswith("the argument 'db' ")
    assert "key=" in message
    assert "0x" not in message  # no repr of the value, which could be anything


def test_a_refusal_says_what_kind_of_thing_it_was() -> None:
    with pytest.raises(TypeError, match="holds a Session, which cannot be part of a cache key"):
        encoded({"db": Session()}, what="the argument 'options'")
    with pytest.raises(TypeError, match="holds a float that is not a number"):
        encoded(float("nan"), what="the argument 'ratio'")


scalars = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(),
    st.floats(allow_nan=False),
    st.text(),
    st.binary(),
    st.decimals(allow_nan=False),
    st.uuids(),
    st.dates(),
    st.datetimes(),
    st.times(),
    st.timedeltas(),
    st.sampled_from(Color),
)
values = st.recursive(
    scalars,
    lambda inner: st.one_of(
        st.lists(inner, max_size=4),
        st.lists(inner, max_size=4).map(tuple),
        st.dictionaries(st.text(max_size=4), inner, max_size=4),
        st.frozensets(st.one_of(st.integers(), st.text(max_size=4)), max_size=4),
    ),
    max_leaves=12,
)


def same(one: object, other: object) -> bool:
    """Equal, of one kind, and so all the way down. Python's `1 == True == 1.0` does not count."""
    if type(one) is not type(other):
        return False
    if isinstance(one, (list, tuple)):
        items, others = cast("Sequence[object]", one), cast("Sequence[object]", other)
        return len(items) == len(others) and all(map(same, items, others))
    if isinstance(one, dict):
        held, against = cast("dict[str, object]", one), cast("dict[str, object]", other)
        return held.keys() == against.keys() and all(same(held[k], against[k]) for k in held)
    if isinstance(one, Decimal):
        return str(one) == str(other)  # 1.0 and 1.00 are kept apart, which costs only a miss
    return one == other


@given(values, values)
def test_two_keys_are_alike_only_for_values_that_are_the_same(one: object, other: object) -> None:
    if key(one) == key(other):
        assert same(one, other)


@given(values)
def test_a_key_is_the_same_every_time(value: object) -> None:
    assert key(value) == key(value)


def lookup(user_id: int, page: int = 1, *, size: int = 20) -> None: ...


def anything(*args: object, **kwargs: object) -> None: ...


LOOKUP = inspect.signature(lookup)


def test_arguments_are_taken_by_name_with_defaults_filled_in() -> None:
    assert arguments(LOOKUP, (42,), {}) == {"user_id": 42, "page": 1, "size": 20}
    assert arguments(LOOKUP, (42, 1), {"size": 20}) == arguments(LOOKUP, (), {"user_id": 42})
    assert arguments(LOOKUP, (42, 2), {}) != arguments(LOOKUP, (42,), {})
    everything = inspect.signature(anything)
    assert arguments(everything, (1, 2), {"a": 3}) == {"args": (1, 2), "kwargs": {"a": 3}}


def test_a_call_that_the_function_would_refuse_is_refused_the_same_way() -> None:
    with pytest.raises(TypeError, match="missing a required argument: 'user_id'"):
        arguments(LOOKUP, (), {})
