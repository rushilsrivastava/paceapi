"""The deadlines a request is running under, for whatever needs to know that one has passed.

A request that is cancelled says nothing about what it was waiting on: its
client may simply have gone away. One that is cancelled because its own
deadline passed says that whatever it was waiting on took too long.
"""

import asyncio
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Final

_UNDER: ContextVar[tuple[asyncio.Timeout, ...]] = ContextVar("paceapi_deadlines", default=())

_JUST_NOW: Final = 0.1
"""How many seconds after a deadline a cancellation is still taken to be that deadline's doing."""


@contextmanager
def under(timeout: asyncio.Timeout) -> Generator[None, None, None]:
    """Note, for the length of a `with` block, that this task runs under a deadline."""
    token = _UNDER.set((*_UNDER.get(), timeout))
    try:
        yield
    finally:
        _UNDER.reset(token)


def passed() -> bool:
    """Whether a deadline this task runs under has passed just now.

    The cancellation a deadline sets off arrives in the loop's next turn.
    One that arrives much later has another cause, and says nothing about
    what the task was waiting on: the loop was held up for longer than the
    request had, or the deadline passed long ago and was not heeded, or
    this is a task that was begun under a deadline and went on after it.
    """
    running = _UNDER.get()
    if not running:
        return False
    now = asyncio.get_running_loop().time()
    return any(timeout.expired() and _lately(timeout.when(), now) for timeout in running)


def _lately(when: float | None, now: float) -> bool:
    return when is not None and now - when <= _JUST_NOW
