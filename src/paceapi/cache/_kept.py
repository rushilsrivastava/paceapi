"""A response as a cache keeps it: its body, and what it was sent with."""

import json
from dataclasses import KW_ONLY, dataclass
from typing import Final, cast, final

_NOT_ONE: Final = "not a kept response"


@final
@dataclass(frozen=True, slots=True)
class Kept:
    """A response as it is kept.

    Attributes:
        status: Its status code.
        headers: The headers it is sent with again, names in lower case.
        etag: Its entity tag.
        payload: Its body.
        built: Whether the endpoint built the response itself. Otherwise
            it returned a value and the framework made the response of
            it, with what was put on the response it hands out for
            headers: that goes with it again each time it is sent.
    """

    status: int
    headers: tuple[tuple[str, str], ...]
    etag: str
    payload: bytes
    _: KW_ONLY
    built: bool = False


@final
class KeptResponses:
    """Writes and reads kept responses.

    A kept response is one line that says how it was sent, and after it
    the body as it was. It has a name of its own, so a response is never
    read as a plain value kept under the same key, nor the other way
    about. A namespace's serializer has no part in it: what is sent is
    what is kept.
    """

    @property
    def name(self) -> str:
        """What everything this writes is stamped with: `"response"`."""
        return "response"

    def fingerprint(self, kind: type[object] | None) -> str:  # noqa: ARG002 - bytes, whatever made them
        """The same for every type: a body is read back as the bytes it is."""
        return "-"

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

    def loads(self, data: bytes, kind: type[object] | None) -> Kept:  # noqa: ARG002 - as above
        """Read a kept response back.

        Raises:
            ValueError: If the bytes are not one.
        """
        line, ended, payload = data.partition(b"\n")
        status, headers, tag, built = _head(line)
        if not ended:
            raise ValueError(_NOT_ONE)
        return Kept(status, headers, tag, payload, built=built)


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
