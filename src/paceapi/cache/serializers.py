"""How a cache turns a value into bytes to keep, and the bytes back into the value."""

import json
import pickle
from typing import Protocol, final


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

        Args:
            kind: The type the value was declared with, or `None` if it
                was declared with none.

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
                cache takes this for a miss.
        """
        ...


@final
class JSONSerializer:
    """Keeps values as JSON. It is what a cache uses unless it is given another.

    JSON keeps text, numbers, true and false, `None`, and lists and
    dictionaries of those. A tuple comes back as a list, and a dictionary's
    keys come back as text.
    """

    @property
    def name(self) -> str:
        """The name kept with every value this wrote: `"json"`."""
        return "json"

    def fingerprint(self, kind: type[object] | None) -> str:  # noqa: ARG002 - not typed yet
        """Say how values of a type are written."""
        return "-"

    def dumps(self, value: object, kind: type[object] | None) -> bytes:  # noqa: ARG002 - as above
        """Write a value as JSON.

        Raises:
            TypeError: If JSON cannot write it.
        """
        try:
            return json.dumps(value, allow_nan=False, separators=(",", ":")).encode()
        except (TypeError, ValueError) as error:
            # The reason names the type that could not be written, and never the value
            # itself, which may be something that must not reach a log.
            msg = (
                f"This value cannot be kept as JSON ({error}). Keep text, numbers, true and "
                "false, None, and lists and dictionaries of those."
            )
            raise TypeError(msg) from error

    def loads(self, data: bytes, kind: type[object] | None) -> object:  # noqa: ARG002 - as above
        """Read a value back from JSON.

        Raises:
            ValueError: If the bytes are not JSON.
        """
        return json.loads(data)


@final
class PickleSerializer:
    """Keeps values with pickle: anything Python can pickle, back exactly as it was.

    ```python
    blobs = cache.namespace("blob", serializer=PickleSerializer())
    ```

    Pickle cannot tell that a class has changed since a value was kept.
    When one does, raise the namespace's `schema` number. A value whose
    class is gone, or that cannot be unpickled, is a miss.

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
