"""Single-flight: one load at a time for each key, shared by everyone who asks meanwhile."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import final


@final
class _Load[T]:
    """A load in flight, and how many are waiting for it."""

    __slots__ = ("task", "waiting")

    def __init__(self, task: asyncio.Future[T]) -> None:
        self.task = task
        self.waiting = 0


@final
class Flight[K, T]:
    """Loads in flight, by key.

    The first caller for a key begins its load. Whoever asks for the same
    key before that load is over waits for it and gets its result, or its
    error, instead of loading again. Once it is over the key is free, and
    nothing is remembered.

    The load runs in a task of its own, with the context its first caller
    had. A caller that is cancelled stops waiting and leaves the load to
    the others. When nobody is left waiting, the load is cancelled.
    """

    def __init__(self) -> None:
        self._loads: dict[K, _Load[T]] = {}

    def __len__(self) -> int:
        return len(self._loads)

    def __contains__(self, key: K) -> bool:
        return key in self._loads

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
        began = flying is None
        if flying is None:
            flying = _Load(asyncio.ensure_future(load()))
            self._loads[key] = flying
            flying.task.add_done_callback(lambda _: self._landed(key, flying))
        flying.waiting += 1
        try:
            return await asyncio.shield(flying.task), began
        finally:
            flying.waiting -= 1
            if not flying.waiting:
                flying.task.cancel()  # which does nothing to a load that is over

    def _landed(self, key: K, flown: _Load[T]) -> None:
        del self._loads[key]
        if not flown.task.cancelled():
            # Looked at here so that an error nobody was left to wait for is not
            # reported by the event loop as one that was never retrieved.
            flown.task.exception()
