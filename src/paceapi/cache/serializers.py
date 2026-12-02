"""How a cache turns a value into bytes to keep, and the bytes back into the value."""

import json
import pickle
from typing import TYPE_CHECKING, Protocol, final

if TYPE_CHECKING:
    from paceapi.cache._pydantic import Typed

_REMEMBERED = 256
"""How many declared types a JSON serializer remembers how to write."""


class Serializer(Protocol):
    """Turns a cache's values into bytes, and back.

    Write one of your own to keep values in another format, and give it to
    a [`Cache`][paceapi.cache.cache.Cache] or to one namespace.

    With every value a cache keeps the serializer's name, the fingerprint
    of the type the value was declared with, and the namespace's schema
    number. A value is read back only by a serializer of the same name,
    for a type with the same fingerprint, under the same number. Anything
    else is a miss, and is replaced by the next value that is kept.
    """

    @property
    def name(self) -> str:
        """A short name of its own, such as `"json"`."""
        ...

    def fingerprint(self, kind: type[object] | None) -> str:
        """Say how values of a type are written, in a few characters.

        Two fingerprints are the same only if what was written for one
        type can be read back as the other. A serializer that cannot tell
        types apart gives the same text for all of them.

        It is asked for on every read and every write, so it should cost
        little: work it out once for each type and remember it.

        Args:
            kind: The type the value was declared with, or `None` if it
                was declared with none. It is whatever was given as
                `type=`: a class, or something like `list[Profile]`, which
                is not one.

        Raises:
            TypeError: If the serializer cannot keep values of that type.
        """
        ...

    def dumps(self, value: object, kind: type[object] | None) -> bytes:
        """Write a value as bytes.

        Args:
            value: The value.
            kind: The type it was declared with, or `None`.

        Raises:
            TypeError: If the value cannot be written, or is not of the
                declared type.
        """
        ...

    def loads(self, data: bytes, kind: type[object] | None) -> object:
        """Read back a value that `dumps` wrote.

        Args:
            data: The bytes.
            kind: The type the reader declared, or `None`.

        Raises:
            ValueError: If the bytes are not a value of that type. The
                cache takes this for a miss, as the ordinary thing it is
                when a type has changed. Anything else that is raised is
                a miss as well, and is told to the cache's observers as
                an error and logged.
        """
        ...


@final
class JSONSerializer:
    """Keeps values as JSON. It is what a cache uses unless it is given another.

    A value declared with a type is written and read back through
    [Pydantic](https://docs.pydantic.dev), and comes back as that type: a
    model as the model, a dataclass as the dataclass, a `dict[int, str]`
    with its keys as numbers. Its fingerprint is taken from the type's JSON
    schema, so a model that gains, loses or changes a field no longer reads
    what the old one kept. Pydantic 2.7 or newer is imported when a type is
    first declared; a recent FastAPI installs it, and so does
    `pip install "paceapi[pydantic]"`.

    A value is kept only if it reads back equal to itself, which is checked
    when it is set. One that would not is refused there: a model with a
    `SecretStr`, which is written masked; a field with `exclude=True` that
    holds something; a model with a private attribute set, which is not
    written; an instance of a subclass of the declared type; a class with
    no `__eq__` of its own.

    A value declared with no type is plain JSON: text, numbers, true and
    false, `None`, and lists and dictionaries of those. A tuple comes back
    as a list, and a dictionary's keys come back as text.
    """

    def __init__(self) -> None:
        self._typed: dict[type[object], Typed] = {}

    @property
    def name(self) -> str:
        """The name kept with every value this wrote: `"json"`."""
        return "json"

    def fingerprint(self, kind: type[object] | None) -> str:
        """Say how values of a type are written.

        Returns:
            Sixteen characters taken from the type's JSON schema, or `"-"`
            for no type.

        Raises:
            TypeError: If Pydantic has no schema for the type.
            ImportError: If a type is declared and Pydantic 2 is not installed.
        """
        return "-" if kind is None else self._for(kind).fingerprint

    def dumps(self, value: object, kind: type[object] | None) -> bytes:
        """Write a value as JSON.

        Raises:
            TypeError: If JSON cannot write it, it is not of the declared
                type, or it would not read back equal to itself.
        """
        if kind is not None:
            return self._for(kind).dump(value)
        try:
            return json.dumps(value, allow_nan=False, separators=(",", ":")).encode()
        except (TypeError, ValueError) as error:
            # The reason names the type that could not be written, and never the value
            # itself, which may be something that must not reach a log.
            msg = (
                f"This value cannot be kept as JSON ({error}). Keep text, numbers, true and "
                "false, None, and lists and dictionaries of those, or pass type= for a value "
                "with a type of its own, such as a Pydantic model or a dataclass."
            )
            # Not chained: from Python 3.14 json's error notes which key it had reached.
            raise TypeError(msg) from None

    def loads(self, data: bytes, kind: type[object] | None) -> object:
        """Read a value back from JSON, as the declared type if there is one.

        Raises:
            ValueError: If the bytes are not JSON, or not a value of that type.
        """
        return json.loads(data) if kind is None else self._for(kind).load(data)

    def _for(self, kind: type[object]) -> "Typed":
        """What writes and reads one declared type, remembered from one call to the next."""
        from paceapi.cache._pydantic import Typed  # noqa: PLC0415 - Pydantic is optional

        try:
            known = self._typed.get(kind)
        except TypeError:  # a type that cannot be a dictionary's key is worked out each time
            return Typed(kind)
        if known is None:
            known = self._typed[kind] = Typed(kind)
            if len(self._typed) > _REMEMBERED:
                del self._typed[next(iter(self._typed))]
        return known


@final
class PickleSerializer:
    """Keeps values with pickle: anything Python can pickle, back exactly as it was.

    ```python
    blobs = cache.namespace("blob", serializer=PickleSerializer())
    ```

    Pickle cannot tell that a class has changed since a value was kept.
    When one does, raise the namespace's `schema` number. A value whose
    class is gone, or that cannot be unpickled, is a miss. A declared type
    is not checked: `type=` tells a type checker what comes back, and
    nothing makes it so.

    Warning:
        Unpickling runs code. Whoever can write to the cache's store can
        run code in every process that reads from it. Use this only with
        a store that nothing you do not trust can write to.
    """

    @property
    def name(self) -> str:
        """The name kept with every value this wrote: `"pickle"`."""
        return "pickle"

    def fingerprint(self, kind: type[object] | None) -> str:  # noqa: ARG002 - one way for every type
        """Say how values of a type are written: all in the same way."""
        return "-"

    def dumps(self, value: object, kind: type[object] | None) -> bytes:  # noqa: ARG002 - as above
        """Pickle a value.

        Raises:
            TypeError: If it cannot be pickled.
        """
        try:
            return pickle.dumps(value)
        except Exception as error:
            # Pickling runs the value's own code, which can raise anything.
            msg = f"A {type(value).__name__} cannot be pickled ({error})."
            raise TypeError(msg) from error

    def loads(self, data: bytes, kind: type[object] | None) -> object:  # noqa: ARG002 - as above
        """Unpickle a value.

        Raises:
            ValueError: If the bytes cannot be unpickled in this process.
        """
        try:
            return pickle.loads(data)  # noqa: S301 - the class's docstring says what this risks
        except Exception as error:
            # Unpickling runs code too, and a class that has gone is an AttributeError.
            msg = "The bytes cannot be unpickled in this process."
            raise ValueError(msg) from error
