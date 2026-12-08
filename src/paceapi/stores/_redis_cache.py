"""The cache's side of the Redis store: what is sent to the server, and what comes back.

Nothing here imports redis-py. The store hands over something that runs a
script or a command, which keeps the one import where the rest of paceapi
expects it.
"""

import math
from collections.abc import AsyncIterator, Callable, Sequence
from typing import Final, Protocol, final
from uuid import uuid4

from paceapi.stores._redis_values import LONGEST_LIFE, OWN_CLOCK_GRACE, text
from paceapi.stores.caching import RENEW_WITH_SEEN, Entry

_BATCH: Final = 500
"""How many keys a sweep asks for, and removes, at a time."""

_SPARE: Final = 60_000
"""How many milliseconds longer than a value its tokens are made to live."""

_NOT_TEXT: Final = (
    "This Redis client was made with decode_responses=True, so it reads every reply as text, "
    "and this value is bytes that are not text: it would be written and could never be read "
    "back. Give the cache's store a client made without decode_responses, or keep values a "
    "serializer writes as text."
)


class Server(Protocol):
    """What the cache's side needs of a Redis client."""

    @property
    def cluster(self) -> bool:
        """Whether keys are spread over slots, so that one script reaches one slot only."""
        ...

    @property
    def reads_as(self) -> str | None:
        """The encoding the client reads replies as text in, or `None` if it hands back bytes."""
        ...

    async def script(self, name: str, keys: Sequence[str], args: Sequence[str | bytes]) -> object:
        """Run one of the cache's scripts as a single step."""
        ...

    async def command(self, *args: str | bytes) -> object:
        """Run one command."""
        ...

    def scan(self, match: str, count: int) -> AsyncIterator[object]:
        """Go through every key that matches a pattern, on every node."""
        ...


def tag(name: str) -> str:
    """What a cluster picks a name's slot by: what its first braces hold, or all of it."""
    start = name.find("{")
    end = name.find("}", start + 1)
    return name if start == -1 or end in {-1, start + 1} else name[start + 1 : end]


@final
class RedisCache:
    """A cache's values and tokens in Redis.

    On one server every call is one script, so a value and its tokens are
    read at one moment. On a cluster a script reaches one slot: the tokens
    that share the value's hash tag are read with it, and any other is read
    first, by a command of its own. A token read a moment early can make a
    value written since look stale, and lets a read that overlaps an
    invalidation give the value as it was just before.
    """

    def __init__(self, server: Server, token_ttl: float) -> None:
        self._server = server
        self._life = str(min(math.ceil(token_ttl * 1000), LONGEST_LIFE))

    async def read(
        self, key: str, tokens: Sequence[str], now: float | None
    ) -> tuple[Entry | None, tuple[str, ...]]:
        near = self._near(key, tokens)
        far = await self._far(tokens, near)
        keys = [key, *(name for name, here in zip(tokens, near, strict=True) if here)]
        args = [_time(now), self._life, *(uuid4().hex for _ in keys[1:])]
        value, under, left, found = _reply(await self._server.script("read", keys, args))
        here = iter(text(token) for token in found)
        current = tuple(next(here) if near[index] else far[index] for index in range(len(tokens)))
        if value is None:
            return None, current
        written_under = tuple(text(under).split("\n")) if text(under) else ()
        value = _bytes(value, self._server.reads_as)
        return Entry(value, written_under, float(text(left))), current

    async def write(  # noqa: PLR0913 - the protocol's own arguments
        self,
        key: str,
        value: bytes,
        *,
        tokens: Sequence[str],
        seen: Sequence[str] | None,
        ttl: float,
        now: float | None,
        renew: str | None,
    ) -> bool:
        if renew is not None and seen is not None:
            raise ValueError(RENEW_WITH_SEEN)
        encoding = self._server.reads_as
        # With no time to live a write is a removal: what it carries is never kept.
        if ttl > 0 and encoding is not None and not _is_text(value, encoding):
            raise ValueError(_NOT_TEXT)
        near = self._near(key, tokens)
        if renew is not None and not near[tokens.index(renew)]:
            await self.replace(renew)  # a token in another slot is renewed by itself, first
            renew = None
        far = await self._far(tokens, near)
        keys = [key, *(name for name, here in zip(tokens, near, strict=True) if here)]
        args: list[str | bytes] = [
            _time(now),
            self._life,
            f"{ttl:.17g}",
            "0" if now is None else str(OWN_CLOCK_GRACE),
            "0" if renew is None else str(keys.index(renew) + 1),
            uuid4().hex,
            "0" if seen is None else "1",
            value,
        ]
        for index in range(len(tokens)):
            given = uuid4().hex if near[index] else far[index]
            args += ["k" if near[index] else "v", given, "" if seen is None else seen[index]]
        kept = text(await self._server.script("write", keys, args)) == "1"
        if kept and ttl > 0 and not all(near):
            await self._outlive(tokens, near, ttl)
        return kept

    async def remove(self, key: str, renew: str | None) -> None:
        if renew is not None and tag(renew) != tag(key) and self._server.cluster:
            await self.replace(renew)
            renew = None
        keys = [key] if renew is None else [key, renew]
        await self._server.script("remove", keys, [uuid4().hex, self._life])

    async def replace(self, token: str) -> None:
        await self._server.command("SET", token, uuid4().hex, "PX", self._life)

    async def sweep(self, prefix: str, gone: Callable[[str], bool] | None = None) -> int:
        removed = 0
        batch: list[str] = []
        async for found in self._server.scan(_escaped(prefix) + "*", _BATCH):
            key = text(found)
            if gone is not None and not gone(key):
                continue
            batch.append(key)
            if len(batch) == _BATCH:
                removed += await self._unlink(batch)
                batch = []
        return removed + await self._unlink(batch)

    async def acquire(self, name: str, ttl: float) -> str | None:
        proof = uuid4().hex
        life = str(max(1, min(math.ceil(ttl * 1000), LONGEST_LIFE)))
        taken = await self._server.command("SET", name, proof, "NX", "PX", life)
        return proof if taken else None  # the server says OK, or nothing

    async def release(self, name: str, held: str) -> None:
        await self._server.script("release", [name], [held])

    def _near(self, key: str, tokens: Sequence[str]) -> list[bool]:
        """Which tokens a script on the value's key can reach: all of them, off a cluster."""
        home = tag(key)
        return [not self._server.cluster or tag(name) == home for name in tokens]

    async def _far(self, tokens: Sequence[str], near: Sequence[bool]) -> dict[int, str]:
        """Read the tokens that live in other slots, making any that is not there."""
        values: dict[int, str] = {}
        for index, name in enumerate(tokens):
            if not near[index]:
                args = [uuid4().hex, self._life]
                values[index] = text(await self._server.script("one", [name], args))
        return values

    async def _outlive(self, tokens: Sequence[str], near: Sequence[bool], ttl: float) -> None:
        """Make the tokens in other slots live at least as long as what was written under them."""
        keep = str(min(math.ceil(ttl * 1000) + OWN_CLOCK_GRACE + _SPARE, LONGEST_LIFE))
        for index, name in enumerate(tokens):
            if not near[index]:
                await self._server.command("PEXPIRE", name, keep, "GT")

    async def _unlink(self, keys: Sequence[str]) -> int:
        """Remove some keys, one command each on a cluster, where they are in many slots."""
        if not keys:
            return 0
        if not self._server.cluster:
            return int(text(await self._server.command("UNLINK", *keys)))
        return sum([int(text(await self._server.command("UNLINK", key))) for key in keys])


def _time(now: float | None) -> str:
    return "" if now is None else f"{now:.17g}"


def _reply(reply: object) -> tuple[object, object, object, Sequence[object]]:
    """A read script's reply, taken apart."""
    value, under, left, found = _sequence(reply)
    return value, under, left, _sequence(found)


def _sequence(reply: object) -> Sequence[object]:
    if not isinstance(reply, (list, tuple)):
        msg = f"The server's reply was not what the cache's script gives: {type(reply).__name__}."
        raise TypeError(msg)
    return reply  # pyright: ignore[reportUnknownVariableType] - whatever the server sent


def reads_as(client: object) -> str | None:
    """The encoding a redis-py client reads every reply as text in: `decode_responses=True`.

    `None` for a client that hands back bytes. Asked of the client as
    redis-py's own code asks. Something that stands in for a client and
    cannot say is taken to hand back bytes.
    """
    encoder: object = getattr(client, "get_encoder", lambda: None)()
    if not getattr(encoder, "decode_responses", False):
        return None
    return str(getattr(encoder, "encoding", "utf-8"))


def _is_text(value: bytes, encoding: str) -> bool:
    """Whether a client that reads replies in an encoding could hand these bytes back."""
    try:
        return value.decode(encoding).encode(encoding) == value
    except (UnicodeError, LookupError):
        return False


def _bytes(value: object, encoding: str | None) -> bytes:
    """A value as bytes: a client that decodes replies hands back text, in its own encoding."""
    return value if isinstance(value, bytes) else str(value).encode(encoding or "utf-8")


def _escaped(prefix: str) -> str:
    """A prefix with nothing in it that a pattern would take for a wildcard."""
    return "".join("\\" + char if char in "\\*?[]" else char for char in prefix)
