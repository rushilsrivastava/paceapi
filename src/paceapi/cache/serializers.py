"""Serializers that convert a cache's values to bytes and back."""

import json
import pickle
from typing import TYPE_CHECKING, Protocol, final

if TYPE_CHECKING:
    from paceapi.cache._pydantic import Typed

_REMEMBERED = 256
"""How many declared types a JSON serializer remembers how to write."""


class Serializer(Protocol):
    """Converts a cache's values to bytes and back.

    Implement one to store values in another format, and pass it to a
    [`Cache`][paceapi.cache.cache.Cache] or to a single namespace.

    With every value, a cache stores the serializer's name, the fingerprint
    of the value's declared type, and the namespace's `schema` number. A
    value is read back only by a serializer with the same name, for a type
    with the same fingerprint, under the same `schema` number. Anything
    else is a miss, and is replaced by the next value that is stored.
    """

    @property
    def name(self) -> str:
        """A short, unique name, such as `"json"`."""
        ...

    def fingerprint(self, kind: type[object] | None) -> str:
        """Return a short string that identifies how values of a type are serialized.

        Two fingerprints are equal only if bytes written for one type can
        be read back as the other. A serializer that cannot tell types
        apart returns the same string for all of them.

        It is called on every read and every write, so it should be cheap:
        compute it once per type and memoize it.

        Args:
            kind: The value's declared type, or `None` if none was
                declared. It is whatever was passed as `type=`: a class,
                or something like `list[Profile]`, which is not one.

        Raises:
            TypeError: If the serializer cannot store values of that type.
        """
        ...

    def dumps(self, value: object, kind: type[object] | None) -> bytes:
        """Serialize a value to bytes.

        Args:
            value: The value.
            kind: The value's declared type, or `None`.

        Raises:
            TypeError: If the value cannot be serialized, or is not of the
                declared type.
        """
        ...

    def loads(self, data: bytes, kind: type[object] | None) -> object:
        """Deserialize a value that `dumps` wrote.

        Args:
            data: The bytes.
            kind: The type the reader declared, or `None`.

        Raises:
            ValueError: If the bytes are not a value of that type. The
                cache treats this as an ordinary miss, which is what it is
                when a type has changed. Any other exception is a miss as
                well, and is reported to the cache's observers as an error
                and logged.
        """
        ...


@final
class JSONSerializer:
    """Serializes values as JSON.

    This is the serializer a cache uses unless it is given another.

    - **Typed values:** A value declared with a type is serialized and
      deserialized through [Pydantic](https://docs.pydantic.dev), and is
      returned as that type: a model as the model, a dataclass as the
      dataclass, a `dict[int, str]` with its keys as integers.
    - **Fingerprint:** A typed value's fingerprint is derived from the
      type's JSON schema, so a model that gains, loses or changes a field
      no longer reads what the old one stored.
    - **Pydantic:** Pydantic 2.7 or newer is imported when a type is first
      declared. A recent FastAPI installs it, and so does
      `pip install "paceapi[pydantic]"`.
    - **Round-trip check:** A value with a declared type is stored only if
      it deserializes equal to itself, which is checked when it is written. A value that would
      not is rejected there: a model with a `SecretStr`, which is
      serialized masked; a field with `exclude=True` that holds a value; a
      model with a private attribute set, which is not serialized; an
      instance of a subclass of the declared type; a class with no `__eq__`
      of its own.
    - **Untyped values:** A value declared with no type is plain JSON:
      strings, numbers, booleans, `None`, and lists and dictionaries of
      those. A tuple is returned as a list, and a dictionary's keys are
      returned as strings.
    """

    def __init__(self) -> None:
        self._typed: dict[type[object], Typed] = {}

    @property
    def name(self) -> str:
        """The name stored with every value this serializer writes: `"json"`."""
        return "json"

    def fingerprint(self, kind: type[object] | None) -> str:
        """Return the fingerprint of a declared type.

        Returns:
            Sixteen characters derived from the type's JSON schema, or
            `"-"` for no type.

        Raises:
            TypeError: If Pydantic has no schema for the type.
            ImportError: If a type is declared and Pydantic 2 is not installed.
        """
        return "-" if kind is None else self._for(kind).fingerprint

    def dumps(self, value: object, kind: type[object] | None) -> bytes:
        """Serialize a value as JSON.

        Raises:
            TypeError: If the value cannot be serialized as JSON, or, where
                a type is declared, is not of that type or would not
                deserialize equal to itself.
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
        """Deserialize a value from JSON, as the declared type if there is one.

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
    """Serializes values with pickle: any picklable object, restored exactly as it was.

    ```python
    blobs = cache.namespace("blob", serializer=PickleSerializer())
    ```

    - **Changed classes:** Pickle cannot detect that a class has changed
      since a value was stored. When one does, increase the namespace's
      `schema` number.
    - **Unreadable values:** A value whose class no longer exists, or that
      cannot be unpickled, is a miss.
    - **Declared types:** A declared type is not checked. `type=` tells a
      type checker what is returned, and nothing enforces it.

    Warning:
        Unpickling executes code. Anyone who can write to the cache's store
        can run code in every process that reads from it. Use this only
        with a store that untrusted parties cannot write to.
    """

    @property
    def name(self) -> str:
        """The name stored with every value this serializer writes: `"pickle"`."""
        return "pickle"

    def fingerprint(self, kind: type[object] | None) -> str:  # noqa: ARG002 - one way for every type
        """Return the fingerprint of a declared type: the same for every type."""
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
