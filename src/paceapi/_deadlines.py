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

_UNDER: ContextVar[tuple[tuple[asyncio.Timeout, float], ...]] = ContextVar(
    "paceapi_deadlines", default=()
)
"""Each deadline this task runs under, and when it began."""

_JUST_NOW: Final = 0.1
"""How many seconds after a deadline a cancellation is still taken to be that deadline's doing."""


@contextmanager
def under(timeout: asyncio.Timeout) -> Generator[None, None, None]:
    """Note, for the length of a `with` block, that this task runs under a deadline."""
    began = asyncio.get_running_loop().time()
    token = _UNDER.set((*_UNDER.get(), (timeout, began)))
    try:
        yield
    finally:
        _UNDER.reset(token)


def passed() -> bool:
    """Whether a deadline this task runs under has passed just now."""
    return given() is not None


def given() -> tuple[float, float] | None:
    """How long the deadline that has just passed gave, and how long ago it passed.

    Both in seconds, or `None` if none has.

    The cancellation a deadline sets off arrives in the loop's next turn.
    One that arrives much later has another cause, and says nothing about
    what the task was waiting on: the loop was held up for longer than the
    request had, or the deadline passed long ago and was not heeded, or
    this is a task that was begun under a deadline and went on after it.
    What a stopped call takes to let go, before the cancellation is seen
    by whoever asks here, is part of that wait: one that takes longer to
    unwind is not told from the others.

    A task begun under a deadline is under it for as long as the deadline
    runs, and is counted here. Whatever sits between a deadline and the
    work may run the work in a task of its own, as Starlette's
    `BaseHTTPMiddleware` does, and that task is stopped when the deadline
    passes as surely as the one that set it.
    """
    running = _UNDER.get()
    if not running:
        return None
    now = asyncio.get_running_loop().time()
    for timeout, began in reversed(running):  # the one nearest the work first
        when = timeout.when()
        if timeout.expired() and when is not None and now - when <= _JUST_NOW:
            return when - began, now - when
    return None
