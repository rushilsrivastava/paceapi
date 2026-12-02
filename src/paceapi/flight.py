"""Single-flight: one load at a time for each key, shared by everyone who asks meanwhile."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import final


@final
class _Load[T]:
    """A load in flight, and who is waiting for it."""

    __slots__ = ("task", "waiting")

    def __init__(self, task: asyncio.Future[T]) -> None:
        self.task = task
        self.waiting: set[asyncio.Future[T]] = set()


@final
class Flight[K, T]:
    """Loads in flight, by key.

    The first caller for a key begins its load. Whoever asks for the same
    key before that load is over waits for it and gets its result, or its
    error, instead of loading again. Once it is over the key is free, and
    nothing is remembered.

    The load runs in a task of its own, with the context its first caller
    had. A caller that is cancelled stops waiting and leaves the load to
    the others. When nobody is left waiting, the load is cancelled and its
    key is free at once.
    """

    def __init__(self) -> None:
        self._loads: dict[K, _Load[T]] = {}

    def __len__(self) -> int:
        return len(self._loads)

    async def run(self, key: K, load: Callable[[], Awaitable[T]]) -> tuple[T, bool]:
        """Get the result of the load for a key, beginning it if none is in flight.

        Args:
            key: What is being loaded.
            load: Makes the value. Called only if no load for the key is
                in flight.

        Returns:
            The result, and whether this caller began the load.

        Raises:
            Exception: Whatever the load raised, to everyone who waited for it.
        """
        flying = self._loads.get(key)
        if flying is not None and flying.task is asyncio.current_task():
            # The load itself, asking for what it is loading. To wait would be to wait
            # for itself, so this one is made here and now.
            return await load(), True
        began = flying is None
        if flying is None:
            flying = _Load(asyncio.ensure_future(load()))
            self._loads[key] = flying
            flying.task.add_done_callback(lambda _: self._landed(key, flying))
        # Each caller waits on something of its own, which the load fills in when it is
        # over. Cancelling a caller then cancels only that caller's waiting.
        waiter: asyncio.Future[T] = asyncio.get_running_loop().create_future()
        flying.waiting.add(waiter)
        try:
            return await waiter, began
        finally:
            flying.waiting.discard(waiter)
            if not flying.waiting and not flying.task.done():
                # Nobody wants it any more. The key is free at once: a load can take a
                # while to stop, and whoever asks meanwhile did nothing to be cancelled for.
                flying.task.cancel()
                del self._loads[key]

    def _landed(self, key: K, flown: _Load[T]) -> None:
        if self._loads.get(key) is flown:
            del self._loads[key]
        task = flown.task
        error = None if task.cancelled() else task.exception()
        for waiter in flown.waiting:
            if waiter.done():
                continue  # a caller that has been cancelled, and has not yet gone
            if task.cancelled():
                waiter.cancel()
            elif error is not None:
                waiter.set_exception(error)
            else:
                waiter.set_result(task.result())
