"""A value made once across processes, under the store's lock."""

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Final

from paceapi.cache._backend import Backend
from paceapi.cache._names import Place, lock_name
from paceapi.cache._values import Codec, Unwritten

_FIRST_LOOK: Final = 0.02
"""How many seconds a caller waits before it first looks again for a value being made."""

_LONGEST_LOOK: Final = 0.2
"""The longest it waits between two looks."""

monotonic = time.monotonic

type Keep = Callable[[tuple[str, ...] | None], Awaitable[bytes | Unwritten]]
"""What makes a value and keeps it under the tokens its caller saw, or only makes it.

It gives the value as it is kept, or what the serializer would not write."""


def reads(codec: Codec, data: bytes) -> bool:
    """Whether what is kept can be read as the value that was asked for."""
    try:
        codec.unpack(data)
    except Exception:  # noqa: BLE001 - anything that cannot be read is as good as nothing
        return False
    return True


async def made_once(
    backend: Backend, where: Place, codec: Codec, seen: tuple[str, ...], keep: Keep
) -> bytes | Unwritten:
    """Make a value under the store's lock, or wait for whoever holds it to.

    The lock is a courtesy between processes and never a promise. A caller
    that does not get it looks for the value now and then, and asks for the
    lock again each time: its holder may have let go without leaving a
    value. It waits only so long, and after that the value is made all the
    same, as it is when the store cannot say who holds the lock.

    Args:
        backend: The cache's store.
        where: The value's place.
        codec: What reads it.
        seen: The tokens as the caller found them. The lock is named for
            them, so nobody waits for a value that is out of date already.
        keep: What makes the value and keeps it.

    Returns:
        The value as it is kept, or what the serializer would not write.
    """
    if not backend.enabled:
        return await keep(seen)  # turned off since the look: no lock, and nothing is kept
    lock = lock_name(where, seen)
    held = await backend.locks.acquire(where.about, lock)
    if held is None:
        backend.tell(where.about, "wait")
        until = monotonic() + backend.locks.longest_wait
        pause = _FIRST_LOOK
        while held is None and monotonic() < until:
            await asyncio.sleep(min(pause, max(0.0, until - monotonic())))
            data, current, _ = await backend.read(where)
            if data is not None and reads(codec, data):
                return data
            if current is None:
                return await keep(None)  # the store is gone: made, and not kept
            # Its holder may have failed, or made a value that was out of date, and let
            # go. Or the tokens have changed: then what is being made is out of date
            # already, and the lock to ask for is another.
            seen, pause = current, min(pause * 1.5, _LONGEST_LOOK)
            if not backend.switch.enabled:
                # Turned off while it waited: no lock is asked for, and the value is made.
                # Asked of the switch itself, as a type checker takes the answer above to stand.
                break
            lock = lock_name(where, seen)
            held = await backend.locks.acquire(where.about, lock)
    try:
        if held:
            # It may have been made between this caller's look and its lock.
            data, _, _ = await backend.read(where)
            if data is not None and reads(codec, data):
                return data
        return await keep(seen)
    finally:
        if held:
            await backend.finish(backend.locks.release(where.about, lock, held))


async def made_again(  # noqa: PLR0913 - what made_once takes, and when a value is due
    backend: Backend,
    where: Place,
    codec: Codec,
    seen: tuple[str, ...],
    keep: Keep,
    *,
    due: Callable[[float], bool],
) -> bytes | Unwritten:
    """Make a value again behind the one running out, by whoever has the lock for it.

    Another process may have made it again between this one's look and its
    lock, and let go. Then there is nothing to make.

    Args:
        backend: The cache's store.
        where: The value's place.
        codec: What reads it.
        seen: The tokens as the caller found them.
        keep: What makes the value and keeps it.
        due: Whether a value the store keeps for this many seconds more
            should be made again.

    Returns:
        The value as it is kept, or what the serializer would not write.
    """
    data, _, left = await backend.read(where)
    if data is not None and reads(codec, data) and not due(left):
        return data
    return await keep(seen)
