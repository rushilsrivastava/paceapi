"""Values of a declared type, written and read through Pydantic.

This module needs Pydantic 2, which FastAPI installs and
`pip install "paceapi[pydantic]"` installs otherwise. Nothing else in
paceapi imports it, and it is imported the first time a value is declared
with a type.
"""

import hashlib
import json
from typing import final

try:
    from pydantic import PydanticUserError, TypeAdapter
except ImportError as _error:
    # Pydantic is missing, or it is Pydantic 1, which has no TypeAdapter. A dependency
    # of Pydantic's own that is missing is not ours to explain.
    if isinstance(_error, ModuleNotFoundError) and _error.name != "pydantic":
        raise
    _needs_pydantic = (
        "Values with a declared type need Pydantic 2.7 or newer. "
        "Install it with: pip install 'paceapi[pydantic]'"
    )
    raise ImportError(_needs_pydantic) from None


@final
class Typed:
    """Values of one declared type: how they are written, read back and told apart.

    Attributes:
        fingerprint: Sixteen characters that change whenever the type's
            JSON schema does, for validating or for serializing.
    """

    def __init__(self, kind: type[object]) -> None:
        self._name = _called(kind)
        try:
            self._adapter: TypeAdapter[object] = TypeAdapter(kind)
            shapes = [
                self._adapter.json_schema(mode="validation"),
                self._adapter.json_schema(mode="serialization"),
            ]
        except PydanticUserError as error:
            msg = (
                f"Values declared as {self._name} cannot be kept as JSON: Pydantic has no "
                "schema for that type. Give the namespace a serializer that can write them."
            )
            raise TypeError(msg) from error
        written = json.dumps(shapes, sort_keys=True).encode()
        self.fingerprint = hashlib.sha256(written).hexdigest()[:16]

    def dump(self, value: object) -> bytes:
        """Write a value as JSON.

        Raises:
            TypeError: If it is not of the declared type, or cannot be written.
        """
        try:
            return self._adapter.dump_json(value, warnings="error")
        except ValueError:
            # Pydantic's own message shows the value, which may be something that must
            # not reach a log. This one names the two types and nothing else.
            msg = f"A {type(value).__name__} cannot be kept as the {self._name} it was declared as."
            raise TypeError(msg) from None

    def load(self, data: bytes) -> object:
        """Read a value back, as the declared type.

        Raises:
            ValueError: If the bytes are not a value of that type.
        """
        return self._adapter.validate_json(data)


def _called(kind: object) -> str:
    """What to call a declared type in a message: a class by its name, the rest as written.

    Typed loosely on purpose: `list[int]` is declared as a type and is not a class.
    """
    return kind.__name__ if isinstance(kind, type) else repr(kind)
