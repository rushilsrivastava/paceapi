"""Values that come back as the type they were declared with."""

import dataclasses
import datetime as dt
import importlib
import importlib.abc
import json
import os
import subprocess
import sys
import types
from collections.abc import Awaitable, Callable, Sequence
from importlib.machinery import ModuleSpec
from typing import Annotated, cast

import pytest
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    Json,
    PrivateAttr,
    SecretStr,
    create_model,
    field_validator,
)

from paceapi import Cache, MemoryStore
from paceapi.cache.serializers import JSONSerializer, PickleSerializer

pytestmark = pytest.mark.anyio


class Profile(BaseModel):
    name: str
    age: int = 0


@dataclasses.dataclass
class Point:
    x: int
    y: int


ADA = Profile(name="Ada", age=36)


async def test_a_model_comes_back_as_itself() -> None:
    ada = Cache(ttl=60).namespace("user").entity(1)
    await ada.set("profile", ADA, type=Profile)
    got = await ada.get("profile", type=Profile)
    assert got == ADA
    assert type(got) is Profile
    assert got is not ADA


@pytest.mark.parametrize(
    ("kind", "value"),
    [
        (list[Profile], [ADA, Profile(name="Grace")]),
        (Point, Point(1, 2)),
        (dict[int, tuple[int, str]], {1: (2, "a")}),
        (set[int], {1, 2}),
        (int, 0),
        (Profile | None, None),
    ],
)
async def test_values_keep_the_types_they_were_declared_with(
    kind: type[object], value: object
) -> None:
    things = Cache(ttl=60).namespace("thing")
    await things.set("it", value, type=kind)
    got = await things.get("it", "missing", type=kind)
    assert got == value
    assert type(got) is type(value)


async def test_what_was_never_set_is_the_default_whatever_its_type() -> None:
    things = Cache(ttl=60).namespace("thing")
    assert await things.get("it", type=Profile) is None
    assert await things.get("it", 0, type=Profile) == 0


Before = create_model("Account", name=(str, ...))
After = create_model("Account", name=(str, ...), is_admin=(bool, False))


async def test_a_changed_model_misses_on_its_own() -> None:
    # Read as the new model, the old value would validate: `is_admin` would be filled in
    # as False for someone who is an admin. The fingerprint is what stops that.
    users = Cache(ttl=60).namespace("user")
    await users.set("account", Before.model_validate({"name": "Ada"}), type=Before)
    assert await users.get("account", type=After) is None
    after = After.model_validate({"name": "Ada", "is_admin": True})
    await users.set("account", after, type=After)
    assert await users.get("account", type=After) == after
    assert await users.get("account", type=Before) is None  # an old process, still running


async def test_the_same_type_declared_twice_is_the_same_type() -> None:
    again = create_model("Account", name=(str, ...))
    users = Cache(ttl=60).namespace("user")
    await users.set("account", Before.model_validate({"name": "Ada"}), type=Before)
    assert await users.get("account", type=again) == again.model_validate({"name": "Ada"})


class Forging:
    """A serializer that stamps its values as the JSON one would, and writes another shape."""

    name = "json"

    def fingerprint(self, kind: type[object] | None) -> str:
        return JSONSerializer().fingerprint(kind)

    def dumps(self, value: object, kind: type[object] | None) -> bytes:
        return b'{"title": "Ada"}'

    def loads(self, data: bytes, kind: type[object] | None) -> object:
        raise AssertionError


async def test_a_value_that_does_not_validate_is_a_miss() -> None:
    store = MemoryStore()
    await Cache(store, ttl=60, serializer=Forging()).namespace("user").set("p", ADA, type=Profile)
    users = Cache(store, ttl=60).namespace("user")
    assert await users.get("p", "missing", type=Profile) == "missing"
    await users.set("p", ADA, type=Profile)
    assert await users.get("p", type=Profile) == ADA


async def test_what_was_kept_with_a_type_is_read_with_it_and_without_one_without() -> None:
    things = Cache(ttl=60).namespace("thing")
    await things.set("typed", {"name": "Ada"}, type=dict[str, str])
    await things.set("plain", {"name": "Ada"})
    assert await things.get("typed") is None
    assert await things.get("plain", type=dict[str, str]) is None
    assert await things.get("typed", type=dict[str, str]) == {"name": "Ada"}
    assert await things.get("plain") == {"name": "Ada"}


async def make_what_is_not_a_profile() -> object:
    return {"name": "Ada"}


async def test_a_value_that_is_not_of_its_declared_type_is_refused() -> None:
    users = Cache(ttl=60).namespace("user")
    with pytest.raises(TypeError, match="cannot be kept as the Profile it was declared as"):
        await users.set("profile", {"name": "Ada"}, type=Profile)
    make = cast("Callable[[], Awaitable[Profile]]", make_what_is_not_a_profile)
    with pytest.raises(TypeError, match="cannot be kept as the Profile it was declared as"):
        await users.get_or_set("profile", make, type=Profile)
    with pytest.raises(TypeError, match=r"cannot be kept as the list\[int\] it was declared as"):
        await users.set("numbers", ["one"], type=list[int])
    assert await users.get("profile", type=Profile) is None


class Camel(BaseModel):
    user_name: str = Field(alias="userName")


async def test_a_model_with_aliases_comes_back_as_itself() -> None:
    users = Cache(ttl=60).namespace("user")
    await users.set("who", Camel(userName="ada"), type=Camel)
    assert await users.get("who", type=Camel) == Camel(userName="ada")


class WithSecret(BaseModel):
    name: str
    token: SecretStr


class WithHidden(BaseModel):
    name: str
    note: str = Field(default="", exclude=True)


class Admin(Profile):
    can_delete: bool = True


class Cents(BaseModel):
    amount: int

    @field_validator("amount", mode="before")
    @classmethod
    def from_whole_units(cls, value: int) -> int:
        return value * 100  # which is applied again to what it wrote


COMES_BACK_WRONG = [
    (Profile, None),
    (float, float("nan")),
    (float | None, float("nan")),
    (WithSecret, WithSecret(name="ada", token=SecretStr("s3cret"))),
    (WithHidden, WithHidden(name="ada", note="s3cret")),
    (Profile, Admin(name="ada")),
    (Cents, Cents(amount=5)),
    (dict[str, object], {"when": dt.date(2026, 12, 1)}),
]


@pytest.mark.parametrize(("kind", "value"), COMES_BACK_WRONG, ids=lambda case: type(case).__name__)
async def test_a_value_that_would_not_come_back_as_it_went_in_is_refused(
    kind: type[object], value: object
) -> None:
    # Kept all the same, some of these could never be read again and the rest would be
    # read as something else: a secret as asterisks, an admin as anyone.
    things = Cache(ttl=60).namespace("thing")
    with pytest.raises(TypeError, match=r"cannot be kept as the .* it was declared as") as refused:
        await things.set("it", value, type=kind)
    assert "s3cret" not in str(refused.value)
    assert refused.value.__cause__ is None
    assert refused.value.__context__ is None

    async def make() -> object:
        return value

    with pytest.raises(TypeError, match=r"cannot be kept as the .* it was declared as"):
        await things.get_or_set("it", make, type=kind)
    assert await things.get("it", "nothing", type=kind) == "nothing"


class Wrapped(BaseModel):
    payload: Json[list[int]]  # given as JSON text, and held as what the text says


async def test_a_value_that_is_kept_comes_back_equal_to_it() -> None:
    things = Cache(ttl=60).namespace("thing")
    hidden = WithHidden(name="ada")  # nothing in the field that is left out
    await things.set("hidden", hidden, type=WithHidden)
    assert await things.get("hidden", type=WithHidden) == hidden
    wrapped = Wrapped.model_validate({"payload": "[1, 2]"})
    await things.set("wrapped", wrapped, type=Wrapped)
    assert await things.get("wrapped", type=Wrapped) == wrapped


def account_before() -> type[BaseModel]:
    class Account(BaseModel):
        model_config = ConfigDict(populate_by_name=True)
        name: str
        is_admin: bool = Field(default=False, alias="isAdmin")

    return Account


def account_after() -> type[BaseModel]:
    class Account(BaseModel):  # the field renamed, and written under the name it always had
        model_config = ConfigDict(populate_by_name=True)
        name: str
        admin: bool = Field(default=False, alias="isAdmin")

    return Account


async def test_a_field_renamed_under_the_same_alias_is_still_read_as_it_was_kept() -> None:
    # The two have one schema, and so one fingerprint. What was kept has to carry the
    # alias, or the renamed field would be filled in with its default.
    old, new = account_before(), account_after()
    assert JSONSerializer().fingerprint(old) == JSONSerializer().fingerprint(new)
    users = Cache(ttl=60).namespace("user")
    await users.set("account", old.model_validate({"name": "Ada", "is_admin": True}), type=old)
    assert await users.get("account", type=new) == new.model_validate(
        {"name": "Ada", "admin": True}
    )


async def test_a_refusal_names_the_type_and_does_not_show_the_value() -> None:
    users = Cache(ttl=60).namespace("user")
    with pytest.raises(TypeError) as refused:
        await users.set("profile", {"password": "s3cret"}, type=Profile)
    assert str(refused.value).startswith("A dict cannot be kept as the Profile it was declared as.")
    assert "s3cret" not in str(refused.value)


async def test_a_model_without_a_declared_type_is_refused_with_a_pointer_to_it() -> None:
    users = Cache(ttl=60).namespace("user")
    with pytest.raises(TypeError, match=r"cannot be kept as JSON.*pass type="):
        await users.set("profile", ADA)


async def test_get_or_set_gives_the_declared_type_whether_made_or_found() -> None:
    users = Cache(ttl=60).namespace("user")
    made: list[int] = []

    async def make() -> list[Profile]:
        made.append(1)
        return [ADA]

    first = await users.get_or_set("profiles", make, type=list[Profile])
    second = await users.get_or_set("profiles", make, type=list[Profile])
    assert first == second == [ADA]
    assert first[0] is not ADA  # a copy the first time too, as it is every time after
    assert made == [1]


class Odd:
    """A class with nothing to say how it is written."""


async def test_a_type_whose_values_cannot_be_kept_is_refused() -> None:
    things = Cache(ttl=60).namespace("thing")
    with pytest.raises(TypeError, match="Values declared as Odd cannot be kept as JSON"):
        await things.get("it", type=Odd)
    with pytest.raises(TypeError, match="Values declared as Odd cannot be kept as JSON"):
        await things.set("it", Odd(), type=Odd)


async def test_pickle_takes_a_declared_type_and_keeps_values_as_ever() -> None:
    things = Cache(ttl=60, serializer=PickleSerializer()).namespace("thing")
    await things.set("it", Odd(), type=Odd)
    assert type(await things.get("it", type=Odd)) is Odd
    assert type(await things.get("it")) is Odd  # pickle writes every type the same way


def test_a_fingerprint_is_a_few_characters_that_follow_the_shape() -> None:
    serializer = JSONSerializer()
    assert serializer.fingerprint(None) == "-"
    assert len(serializer.fingerprint(Profile)) == 16
    assert serializer.fingerprint(Profile) == JSONSerializer().fingerprint(Profile)
    assert serializer.fingerprint(Before) != serializer.fingerprint(After)
    assert serializer.fingerprint(list[Profile]) != serializer.fingerprint(Profile)


def test_the_types_a_serializer_remembers_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    worked_out: list[object] = []
    real = importlib.import_module("paceapi.cache._pydantic").Typed

    def counting(kind: type[object]) -> object:
        worked_out.append(kind)
        return real(kind)

    monkeypatch.setattr("paceapi.cache._pydantic.Typed", counting)
    serializer = JSONSerializer()
    models = [create_model(f"Made{number}", n=(int, ...)) for number in range(257)]
    marks = [serializer.fingerprint(model) for model in models]
    assert len(set(marks)) == len(worked_out) == 257
    assert [serializer.fingerprint(model) for model in models[1:]] == marks[1:]
    assert len(worked_out) == 257  # the newest 256 were remembered
    assert serializer.fingerprint(models[0]) == marks[0]
    assert len(worked_out) == 258  # and the oldest had made room, so it was worked out again


async def test_a_type_that_cannot_be_a_dictionary_key_still_works() -> None:
    odd_but_fine = cast("type[int]", Annotated[int, []])
    things = Cache(ttl=60).namespace("thing")
    await things.set("it", 3, type=odd_but_fine)
    assert await things.get("it", type=odd_but_fine) == 3


# Without Pydantic


class Refusing(importlib.abc.MetaPathFinder):
    """Makes importing Pydantic fail the way it does when a module cannot be found."""

    def __init__(self, missing: str, error: type[ImportError] = ModuleNotFoundError) -> None:
        self._missing = missing
        self._error = error

    def find_spec(
        self, fullname: str, path: Sequence[str] | None, target: types.ModuleType | None = None
    ) -> ModuleSpec | None:
        if fullname.split(".", maxsplit=1)[0] in {"pydantic", "pydantic_core"}:
            msg = f"No module named {self._missing!r}"
            raise self._error(msg, name=self._missing)
        return None


def forget_pydantic(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(sys.modules):
        if name == "paceapi.cache._pydantic" or name.split(".")[0] in {"pydantic", "pydantic_core"}:
            monkeypatch.delitem(sys.modules, name)


async def test_without_pydantic_a_declared_type_says_what_to_install(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    forget_pydantic(monkeypatch)
    monkeypatch.setattr(sys, "meta_path", [Refusing("pydantic"), *sys.meta_path])
    things = Cache(ttl=60).namespace("thing")
    with pytest.raises(ImportError, match=r"pip install 'paceapi\[pydantic\]'"):
        await things.get("it", type=int)
    # And without a declared type nothing needs it.
    await things.set("it", [1, 2])
    assert await things.get("it") == [1, 2]


async def test_pydantic_1_says_what_to_install_too(monkeypatch: pytest.MonkeyPatch) -> None:
    forget_pydantic(monkeypatch)
    monkeypatch.setitem(sys.modules, "pydantic", types.ModuleType("pydantic"))  # no TypeAdapter
    with pytest.raises(ImportError, match=r"need Pydantic 2\.7 or newer"):
        await Cache(ttl=60).namespace("thing").get("it", type=int)


def a_pydantic_that_says_it_is(monkeypatch: pytest.MonkeyPatch, version: str) -> None:
    """Have the Pydantic that is installed give another version, and be looked at afresh."""
    monkeypatch.delitem(sys.modules, "paceapi.cache._pydantic", raising=False)
    monkeypatch.setattr("pydantic.VERSION", version)


@pytest.mark.parametrize("version", ["2.6.4", "2.0", "1.10.13"])
async def test_a_pydantic_older_than_the_oldest_that_works_says_so(
    monkeypatch: pytest.MonkeyPatch, version: str
) -> None:
    # 2.0 to 2.6 have everything this imports, and cannot refuse a value of the wrong type.
    a_pydantic_that_says_it_is(monkeypatch, version)
    with pytest.raises(ImportError) as raised:
        await Cache(ttl=60).namespace("thing").get("it", type=int)
    assert str(raised.value) == (
        "Values with a declared type need Pydantic 2.7 or newer. "
        f"Install it with: pip install 'paceapi[pydantic]' This is Pydantic {version}."
    )


@pytest.mark.parametrize("version", ["2.7.0", "2.10.0b1", "3.0.1"])
async def test_the_oldest_pydantic_that_works_and_any_newer_are_taken(
    monkeypatch: pytest.MonkeyPatch, version: str
) -> None:
    a_pydantic_that_says_it_is(monkeypatch, version)
    things = Cache(ttl=60).namespace("thing")
    await things.set("it", 3, type=int)
    assert await things.get("it", type=int) == 3


@pytest.mark.parametrize("error", [ModuleNotFoundError, ImportError])
async def test_a_pydantic_whose_own_dependency_is_missing_or_too_old_says_which(
    monkeypatch: pytest.MonkeyPatch, error: type[ImportError]
) -> None:
    forget_pydantic(monkeypatch)
    refusing = Refusing("typing_extensions", error)
    monkeypatch.setattr(sys, "meta_path", [refusing, *sys.meta_path])
    with pytest.raises(error, match="typing_extensions") as raised:
        await Cache(ttl=60).namespace("thing").get("it", type=int)
    assert "paceapi[pydantic]" not in str(raised.value)


def test_a_fingerprint_is_the_same_in_every_process() -> None:
    # A set has no order, and what it is written as can follow the order Python happens
    # to keep it in, which differs from one process to the next. Processes that share a
    # store have to agree, or each would take the other's values for another shape.
    script = (
        "from pydantic import BaseModel\n"
        "from paceapi.cache.serializers import JSONSerializer\n"
        "class Tagged(BaseModel):\n"
        "    tags: set[str] = {'red', 'green', 'blue', 'cyan', 'magenta', 'yellow'}\n"
        "print(JSONSerializer().fingerprint(Tagged))\n"
    )
    marks = {
        subprocess.run(  # noqa: S603 - our own interpreter, running these few lines
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            check=True,
            env={**os.environ, "PYTHONHASHSEED": seed},
        ).stdout.strip()
        for seed in ("1", "2", "3", "4")
    }
    assert len(marks) == 1
    assert len(marks.pop()) == 16


def test_what_has_no_order_of_its_own_does_not_change_a_fingerprint() -> None:
    settled = importlib.import_module("paceapi.cache._pydantic").settled
    one = {"properties": {"tags": {"default": ["b", "a", 3], "enum": [2, 1]}}, "required": ["x"]}
    other = {"required": ["x"], "properties": {"tags": {"enum": [1, 2], "default": [3, "a", "b"]}}}
    assert json.dumps(settled(one), sort_keys=True) == json.dumps(settled(other), sort_keys=True)
    # A list of schemas is in the order that matters, and is left in it.
    first = {"prefixItems": [{"type": "integer"}, {"type": "string"}]}
    second = {"prefixItems": [{"type": "string"}, {"type": "integer"}]}
    assert settled(first) != settled(second)


class Counted(BaseModel):
    """A model that keeps something beside its fields."""

    name: str
    _seen: int = PrivateAttr(default=0)

    def see(self) -> None:
        """Count one more look, where no field shows it."""
        self._seen += 1


@dataclasses.dataclass(eq=False)
class Unequal:
    """A class whose instances are equal only to themselves."""

    name: str


async def test_the_refusal_names_what_is_not_written_and_what_is_never_equal() -> None:
    # Two causes the message did not name: both look like a value that should be kept.
    users = Cache(ttl=60).namespace("user")
    seen = Counted(name="Ada")
    seen.see()
    with pytest.raises(TypeError, match="a model's private attributes are not written"):
        await users.set("counted", seen, type=Counted)
    with pytest.raises(TypeError, match="a class with no `__eq__` of its own is equal only"):
        await users.set("unequal", Unequal("Ada"), type=Unequal)
