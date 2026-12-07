"""An app's response, held until it is whole so that it can be kept."""

from collections.abc import Awaitable, Callable, Sequence
from typing import final

from starlette.responses import Response
from starlette.types import Message, Send

from paceapi.cache._http import for_one_caller, in_place_of_cache_control, vary

type Headers = list[tuple[bytes, bytes]]
"""A response's headers, as an app sends them."""


@final
class Held:
    """An app's response on its way out: held until it is whole, or let through.

    It is held from its start, if the start says it could be kept, to
    its last body message, and then handed over whole. It is let through
    as it comes when the start says it will not be kept, when it grows
    longer than is kept, and when the app sends anything this does not
    know how to keep. What an app sends before its response starts is
    passed on, and what it sends after the end is dropped.

    Args:
        send: Where the response goes.
        most: The longest body, in bytes, that is held.
        passed: Marks the message that starts a response that is let
            through.
        worth_holding: Says, from the message a response starts with and
            its headers in lower case, whether it could be kept at all.
        whole: Called with the response once it is whole. It sends it.
    """

    def __init__(
        self,
        send: Send,
        most: int,
        passed: Callable[[Message], Message],
        worth_holding: Callable[[Message, Sequence[tuple[str, str]]], bool],
        whole: Callable[[Response], Awaitable[None]],
    ) -> None:
        self._send = send
        self._most = most
        self._passed = passed
        self._worth_holding = worth_holding
        self._whole = whole
        self._start: Message = {}  # empty until a response that is held has started
        self._headers: list[tuple[bytes, bytes]] = []
        self._body = bytearray()
        self._done = False
        self._through = False

    async def send(self, message: Message) -> None:
        """Take one message of the response from the app."""
        kind = message["type"]
        if self._through:
            await self._send(message)
        elif self._done:
            pass  # whatever an app sends after the end of its response is no part of it
        elif not self._start:
            await self._begin(message)
        elif kind == "http.response.body":
            self._body += message.get("body", b"")
            more = bool(message.get("more_body", False))
            if len(self._body) > self._most:
                await self._let_go(more=more)
            elif not more:
                self._done = True
                await self._whole(self._response())
        else:
            # Something else: a second start, a file for the server to send. Nothing to keep.
            await self._let_go(more=True)
            await self._send(message)

    async def over(self) -> None:
        """Pass on what is still held, now that the app is done without finishing it."""
        if self._start and not self._done and not self._through:
            await self._let_go(more=True)

    async def _begin(self, message: Message) -> None:
        if message["type"] != "http.response.start":
            await self._send(message)  # what comes before a response is no part of it
            return
        # Names in lower case, as the protocol asks and not every app does.
        self._headers = [(name.lower(), value) for name, value in message.get("headers", [])]
        read = [(name.decode("latin-1"), value.decode("latin-1")) for name, value in self._headers]
        if self._worth_holding(message, read):
            self._start = message
        else:
            self._through = True
            await self._send(self._passed(message))

    def _response(self) -> Response:
        """The response, whole: sent as one piece of a known length, however it came."""
        response = Response(bytes(self._body), self._start["status"])
        said = any(name == b"content-length" for name, _ in self._headers)
        length = (
            [] if said else [each for each in response.raw_headers if each[0] == b"content-length"]
        )
        response.raw_headers = [*self._headers, *length]
        return response

    async def _let_go(self, *, more: bool) -> None:
        """Send on what has been held, and from now on whatever comes."""
        self._through = True
        await self._send(self._passed(self._start))
        if self._body:
            await self._send(
                {"type": "http.response.body", "body": bytes(self._body), "more_body": more}
            )
        self._body.clear()


def saying(
    start: Message, said: str, *, private: bool = False, varying: Sequence[str] = ()
) -> Message:
    """The message that starts a response, with how this cache came by it added to it.

    With `private` it is said to be for one caller as well, as a kept one
    is: added to what the response says of keeping it, unless that says
    so already of the whole response, with `public` taken out. It is then
    sent without the headers a CDN or a proxy goes by in place of
    `Cache-Control`. The headers in `varying` are added to its `Vary`, so
    that whatever keeps it further on tells callers apart by them.
    """
    headers = list(start.get("headers", []))
    status = ", ".join([*_values(headers, b"cache-status"), said])
    headers = _put(headers, b"cache-status", status)
    if private:
        controls = _values(headers, b"cache-control")
        headers = [
            each
            for each in headers
            if not in_place_of_cache_control(each[0].decode("latin-1").lower())
        ]
        headers = _put(headers, b"cache-control", for_one_caller(controls))
    told = vary(", ".join(_values(headers, b"vary")) or None, varying) if varying else None
    if told is not None:
        headers = _put(headers, b"vary", told)
    return {**start, "headers": headers}


def _values(headers: Headers, name: bytes) -> list[str]:
    return [value.decode("latin-1") for each, value in headers if each.lower() == name]


def _put(headers: Headers, name: bytes, value: str) -> Headers:
    """Headers with one of them written as one line, after the others."""
    rest = [pair for pair in headers if pair[0].lower() != name]
    return [*rest, (name, value.encode("latin-1"))]
