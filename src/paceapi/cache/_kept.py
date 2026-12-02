"""A response as a cache keeps it: what was returned, and what it was sent with."""

import json
from dataclasses import KW_ONLY, dataclass
from typing import Final, cast, final

from paceapi.cache._http import etag
from paceapi.cache.serializers import Serializer

_NOT_ONE: Final = "not a kept response"


@final
@dataclass(frozen=True, slots=True)
class Kept:
    """A response as it is kept.

    Attributes:
        status: Its status code.
        headers: The headers it is sent with again, names in lower case.
        etag: Its entity tag.
        payload: The body of a response the endpoint built itself, or what
            it returned as the namespace's serializer wrote it.
        value: What the endpoint returned, where it built no response.
        built: Whether the endpoint built the response itself.
    """

    status: int
    headers: tuple[tuple[str, str], ...]
    etag: str
    payload: bytes
    value: object = None
    _: KW_ONLY
    built: bool = False

    @classmethod
    def of_value(cls, value: object, payload: bytes) -> "Kept":
        """Keep what an endpoint returned, to be made a response of again each time.

        Its entity tag is weak: the bytes that are sent are written anew
        for each response, and are only promised to mean the same.

        Args:
            value: What the endpoint returned.
            payload: The value as the namespace's serializer wrote it.
        """
        return cls(200, (), etag(payload, weak=True), payload, value)


@final
class KeptResponses:
    """Writes and reads kept responses, over the serializer of the values in them.

    A kept response is one line that says how it was sent, and after it
    the bytes: a body as it was, or a value as the serializer underneath
    wrote it. It has a name of its own, so a response is never read as a
    plain value kept under the same key, nor the other way about.
    """

    def __init__(self, inner: Serializer) -> None:
        self._inner = inner

    @property
    def name(self) -> str:
        """The name of the serializer underneath, marked as a response's."""
        return f"response:{self._inner.name}"

    def fingerprint(self, kind: type[object] | None) -> str:
        """The fingerprint the serializer underneath gives the type."""
        return self._inner.fingerprint(kind)

    def dumps(self, value: object, kind: type[object] | None) -> bytes:  # noqa: ARG002 - written already
        """Write a kept response.

        Raises:
            TypeError: If it is given anything else.
        """
        if not isinstance(value, Kept):
            msg = f"this writes a kept response, not a {type(value).__name__}."
            raise TypeError(msg)
        head = [value.status, value.headers, value.etag, value.built]
        return json.dumps(head, separators=(",", ":")).encode() + b"\n" + value.payload

    def loads(self, data: bytes, kind: type[object] | None) -> Kept:
        """Read a kept response back.

        Raises:
            ValueError: If the bytes are not one.
        """
        line, ended, payload = data.partition(b"\n")
        status, headers, tag, built = _head(line)
        if not ended:
            raise ValueError(_NOT_ONE)
        value = None if built else self._inner.loads(payload, kind)
        return Kept(status, headers, tag, payload, value, built=built)


def _head(line: bytes) -> tuple[int, tuple[tuple[str, str], ...], str, bool]:
    """Read the line that says how a kept response was sent."""
    try:
        head: object = json.loads(line)
    except ValueError as error:
        raise ValueError(_NOT_ONE) from error
    parts = cast("list[object]", head) if isinstance(head, list) else []
    if len(parts) != 4:  # noqa: PLR2004 - the four things on the line
        raise ValueError(_NOT_ONE)
    status, headers, tag, built = parts
    if not (
        isinstance(status, int)
        and isinstance(headers, list)
        and isinstance(tag, str)
        and isinstance(built, bool)
    ):
        raise ValueError(_NOT_ONE)  # noqa: TRY004 - bytes that are not one, not a wrong argument
    return status, tuple(_pair(pair) for pair in cast("list[object]", headers)), tag, built


def _pair(pair: object) -> tuple[str, str]:
    """Read one header: a name and a value."""
    match pair:
        case [str(name), str(value)]:
            return name, value
        case _:
            raise ValueError(_NOT_ONE)
