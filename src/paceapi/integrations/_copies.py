"""A response copied for whoever asked for the same thing while it was being made."""

from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, NamedTuple, final

from starlette.datastructures import Headers
from starlette.types import Message, Send

from paceapi.integrations._kept_responses import all_of, of_a_limit, refused

if TYPE_CHECKING:
    import asyncio


class Shared(NamedTuple):
    """A response to send to everyone who waited for it."""

    status: int
    headers: tuple[tuple[bytes, bytes], ...]
    body: bytes
    asked: Headers
    """The headers of the request it was made for."""
    depends_on: tuple[str, ...]
    """The request headers its own `Vary` names."""

    def is_for(self, headers: Headers) -> bool:
        """Whether a request that carries these headers asked for what this answers."""
        return all(headers.getlist(name) == self.asked.getlist(name) for name in self.depends_on)

    async def to(self, send: Send) -> None:
        """Send it to one of them."""
        # A list of its own for each. What is outside this edits the headers it is
        # handed, in place, as `GZipMiddleware` and `BaseHTTPMiddleware` do: an edit
        # made for one caller must not be there for the next.
        start = {"type": "http.response.start", "status": self.status, "headers": [*self.headers]}
        await send(start)
        await send({"type": "http.response.body", "body": self.body})


@final
class Asking:
    """A request the app is answering, and how many are waiting to be sent its response."""

    __slots__ = ("decided", "waiting")

    def __init__(self, decided: "asyncio.Future[Shared | None]") -> None:
        self.decided = decided
        self.waiting = 0


@final
class Copy:
    """A copy being made of a response, as it goes out to the caller it was made for.

    The start of the response has gone out to that caller already. Its
    body is kept back until the copy is whole, or is known not to be one
    to share: the app must not be kept waiting on how fast one caller
    takes a piece while others are waiting on the app.
    """

    __slots__ = ("_body", "_depends_on", "_headers", "_kept_back", "_length", "_spoilt", "_status")

    def __init__(
        self,
        status: int,
        headers: Sequence[tuple[bytes, bytes]],
        length: int,
        depends_on: Sequence[str],
    ) -> None:
        self._status = status
        self._headers = tuple(headers)
        self._length = length
        self._depends_on = tuple(depends_on)
        self._body = bytearray()
        self._kept_back: list[Message] = []
        self._spoilt = False

    def over_with(self, message: Message) -> bool:
        """Take the next thing the app sends, and say whether the copy is over with it."""
        # A copy of the message: an app may send the same dictionary again, changed.
        self._kept_back.append({**message})
        if message["type"] != "http.response.body":
            # A file for the server to send, a second start: nothing that can be copied.
            self._spoilt = True
            return True
        self._body += message.get("body", b"")
        longer = len(self._body) > self._length  # than it said it would be
        return longer or not message.get("more_body", False)

    def shared(self, asked: Headers) -> Shared | None:
        """The copy, to be shared, if it is whole: every byte the response said it had."""
        if self._spoilt or len(self._body) != self._length:
            return None
        return Shared(self._status, self._headers, bytes(self._body), asked, self._depends_on)

    def kept_back(self) -> list[Message]:
        """What was kept back from the caller the response is for, to be sent on now."""
        kept, self._kept_back = self._kept_back, []
        return kept


def copy_of(start: Message, *, for_one: bool, most: int, also: Sequence[str] = ()) -> Copy | None:
    """Begin a copy of a response, if the message it starts with says it may be shared.

    That is a response the response cache would keep: one that succeeded,
    sets no cookie, and does not say `no-store` or `no-cache`, nor
    `private` unless it is for one caller. It has to say how long it is,
    and be no longer than is copied: one that does not say is a stream.
    And it must not depend on everything about a request, as `Vary: *`
    says.

    Args:
        start: The message the response starts with.
        for_one: Whether that request said who it is from.
        most: The longest body, in bytes, that is copied.
        also: Request headers the response depends on besides those its
            own `Vary` names.
    """
    raw: list[tuple[bytes, bytes]] = [(name, value) for name, value in start.get("headers", [])]
    read = [(name.decode("latin-1").lower(), value.decode("latin-1")) for name, value in raw]
    depends_on = [
        name.strip().lower()
        for line in all_of(read, "vary")
        for name in line.split(",")
        if name.strip()
    ]
    depends_on.extend(also)
    lengths = all_of(read, "content-length")
    if (
        start.get("trailers")
        or len(lengths) != 1
        or not (lengths[0].isascii() and lengths[0].isdigit())
        or int(lengths[0]) > most
        or "*" in depends_on
        or refused(start["status"], read, for_one=for_one, varying=depends_on) is not None
    ):
        return None
    # A rate limit's headers are about one request, and whoever waited was not counted.
    kept = [pair for pair, (name, _) in zip(raw, read, strict=True) if not of_a_limit(name)]
    return Copy(start["status"], kept, int(lengths[0]), depends_on)


@final
class Passing:
    """The first request's response on its way out, copied for whoever is waiting for it.

    Args:
        send: Where the response goes: to the caller it was made for.
        asking: The request, and how many are waiting on it.
        decide: Lets those who wait go, with the copy or with nothing.
        asked: The request's headers.
        for_one: Whether the request said who it is from.
        most: The longest body, in bytes, that is copied.
        also_by: Asked when the response starts. Gives the request
            headers that say who a request is from and were not known
            when this one was matched: the copy is for requests that
            carry the same. `None` if the request is no longer from
            whoever it was from when it was matched.
    """

    def __init__(  # noqa: PLR0913 - what one request's response needs, handed over once
        self,
        send: Send,
        asking: Asking,
        decide: Callable[[Shared | None], None],
        asked: Headers,
        *,
        for_one: bool,
        most: int,
        also_by: Callable[[], Sequence[str] | None],
    ) -> None:
        self._send = send
        self._asking = asking
        self._decide = decide
        self._asked = asked
        self._for_one = for_one
        self._most = most
        self._also_by = also_by
        self._copy: Copy | None = None

    async def send(self, message: Message) -> None:
        """Take one message of the response from the app."""
        if self._asking.decided.done():
            await self._send(message)
        elif self._copy is not None:
            if not self._asking.waiting:
                # Whoever was waiting has gone. Nothing is kept back from this caller
                # for a copy that nobody is there to be sent.
                self._decide(None)
                await self.over()
                await self._send(message)
            elif self._copy.over_with(message):
                # Decided before any of it is sent on: whoever waits does not wait on
                # how fast the first caller takes its own.
                self._decide(self._copy.shared(self._asked))
                await self.over()
        elif message["type"] == "http.response.start":
            # Copied only if someone is waiting for it, and only if it was made for
            # whoever they were matched with.
            also = self._also_by() if self._asking.waiting else None
            if also is not None:
                self._copy = copy_of(message, for_one=self._for_one, most=self._most, also=also)
            if self._copy is None:
                self._decide(None)
            await self._send(message)  # the start is never kept back
        else:
            await self._send(message)  # what comes before a response is no part of it

    async def over(self) -> None:
        """Send on whatever is still kept back of the response."""
        if self._copy is not None:
            for kept_back in self._copy.kept_back():
                await self._send(kept_back)
