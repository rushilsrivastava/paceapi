"""Values of a declared type, written and read through Pydantic.

This module needs Pydantic 2, which FastAPI installs and
`pip install "paceapi[pydantic]"` installs otherwise. Nothing else in
paceapi imports it, and it is imported the first time a value is declared
with a type.
"""

import hashlib
import json
from typing import cast, final

_NEEDS_PYDANTIC = (
    "Values with a declared type need Pydantic 2.7 or newer. "
    "Install it with: pip install 'paceapi[pydantic]'"
)

try:
    from pydantic import VERSION, PydanticUserError, TypeAdapter
except ImportError as _error:
    # Pydantic is missing, or it is Pydantic 1, which has none of these. A dependency
    # of Pydantic's own that is missing or too old is not ours to explain.
    if _error.name != "pydantic":
        raise
    raise ImportError(_NEEDS_PYDANTIC) from None

if tuple(int(number) for number in VERSION.split(".")[:2]) < (2, 7):
    # 2.0 to 2.6 have all of the above, and cannot refuse to write a value that is not
    # of its declared type.
    _too_old = f"{_NEEDS_PYDANTIC} This is Pydantic {VERSION}."
    raise ImportError(_too_old)


@final
class Typed:
    """Values of one declared type: how they are written, read back and told apart.

    Attributes:
        fingerprint: Sixteen characters that change whenever the type's
            JSON schema does.
    """

    def __init__(self, kind: type[object]) -> None:
        self._name = _called(kind)
        try:
            self._adapter: TypeAdapter[object] = TypeAdapter(kind)
            # The schema for validating: it is what decides whether bytes that were
            # kept can be read, and every value is read back before it is kept.
            shape = self._adapter.json_schema(mode="validation")
        except PydanticUserError as error:
            msg = (
                f"Values declared as {self._name} cannot be kept as JSON: Pydantic has no "
                "schema for that type. Give the namespace a serializer that can write them."
            )
            raise TypeError(msg) from error
        written = json.dumps(settled(shape), sort_keys=True).encode()
        self.fingerprint = hashlib.sha256(written).hexdigest()[:16]

    def dump(self, value: object) -> bytes:
        """Write a value as JSON, having made sure that it reads back as the same value.

        Raises:
            TypeError: If it is not of the declared type, cannot be written,
                or would not be equal to itself when read back.
        """
        try:
            # By alias, because that is how it is read and what the fingerprint is of.
            data = self._adapter.dump_json(value, by_alias=True, round_trip=True, warnings="error")
            if self._adapter.validate_json(data) == value:
                return data
        except ValueError:
            pass
        # Said here, outside the handler, so that Pydantic's own error is not attached:
        # its message shows the value, which may be something that must not reach a log.
        msg = (
            f"A {type(value).__name__} cannot be kept as the {self._name} it was declared "
            "as. Either it is not one, or what would be read back is not equal to it: a "
            "secret is written masked, a field can be left out of what is written, a "
            "model's private attributes are not written, without a type for it a date "
            "comes back as text, and a class with no `__eq__` of its own is equal only to "
            "the one object."
        )
        raise TypeError(msg)

    def load(self, data: bytes) -> object:
        """Read a value back, as the declared type.

        Raises:
            ValueError: If the bytes are not a value of that type.
        """
        return self._adapter.validate_json(data)


def settled(shape: object) -> object:
    """A JSON schema with what has no order of its own put into one.

    A list of plain values in a schema is a set of things: the members of
    an enum, the names that are required, a default that was a `set`. How
    it happens to be ordered can differ from one process to the next, and
    processes that share a store have to work out the same fingerprint. A
    list of schemas is left as it is: there the order is the meaning.
    """
    if isinstance(shape, dict):
        held = cast("dict[str, object]", shape)
        return {name: settled(inside) for name, inside in held.items()}
    if isinstance(shape, list):
        items = [settled(item) for item in cast("list[object]", shape)]
        if not any(isinstance(item, (dict, list)) for item in items):
            return sorted(items, key=json.dumps)
        return items
    return shape


def _called(kind: object) -> str:
    """What to call a declared type in a message: a class by its name, the rest as written.

    Typed loosely on purpose: `list[int]` is declared as a type and is not a class.
    """
    return kind.__name__ if isinstance(kind, type) else repr(kind)
