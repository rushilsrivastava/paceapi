"""The deadlines a request is running under, for whatever needs to know that one has passed.

A request that is cancelled says nothing about what it was waiting on: its
client may simply have gone away. One that is cancelled because its own
deadline passed says that whatever it was waiting on took too long.
"""

import asyncio
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar

_UNDER: ContextVar[tuple[asyncio.Timeout, ...]] = ContextVar("paceapi_deadlines", default=())


@contextmanager
def under(timeout: asyncio.Timeout) -> Generator[None, None, None]:
    """Note, for the length of a `with` block, that this task runs under a deadline."""
    token = _UNDER.set((*_UNDER.get(), timeout))
    try:
        yield
    finally:
        _UNDER.reset(token)


def passed() -> bool:
    """Whether a deadline this task runs under has passed."""
    return any(timeout.expired() for timeout in _UNDER.get())
