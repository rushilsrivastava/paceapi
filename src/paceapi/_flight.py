"""Single-flight: one load at a time for each key, shared by everyone who asks meanwhile."""

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from functools import partial
from typing import final


@final
class _Again:
    """What a caller is told when the load it was waiting for was left by whoever began it."""


@final
class _Load[T]:
    """A load in flight, and who is waiting for it."""

    __slots__ = ("task", "waiting")

    def __init__(self, task: asyncio.Future[T]) -> None:
        self.task = task
        self.waiting: set[asyncio.Future[T | _Again]] = set()

    async def stopped(self) -> None:
        """Wait until the load is over, however often the caller is cancelled meanwhile.

        A caller can be cancelled again while it waits: an anyio cancel
        scope, which is how Starlette cancels a request, cancels a waiting
        task on every turn of the loop. That is no reason to stop waiting,
        and the cancellation the caller came here with is still raised.
        """
        while not self.task.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait({self.task})


@final
class Flight[K, T]:
    """Loads in flight, by key.

    The first caller for a key begins its load. Whoever asks for the same
    key before that load is over waits for it and gets its result, or its
    error, instead of loading again. Once it is over the key is free, and
    nothing is remembered.

    The load runs in a task of its own, with the context its first caller
    had, and it is that caller's: what it loads with may be closed when
    the caller is gone, as a request's database session is. If the caller
    that began a load is cancelled, the load is cancelled, and the caller
    goes on only when the load has stopped. One of those still waiting
    begins a load of its own for the rest, without waiting for that. Any
    other caller that is cancelled stops waiting and leaves the load to
    the others.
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
        while True:
            flying = self._loads.get(key)
            if flying is not None and flying.task is asyncio.current_task():
                # The load itself, asking for what it is loading. To wait would be to
                # wait for itself, so this one is made here and now.
                return await load(), True
            began = flying is None
            if flying is None:
                flying = _Load(asyncio.ensure_future(load()))
                self._loads[key] = flying
                flying.task.add_done_callback(partial(self._landed, key, flying))
            # Each caller waits on something of its own, which the load fills in when it
            # is over. Cancelling a caller then cancels only that caller's waiting.
            waiter: asyncio.Future[T | _Again] = asyncio.get_running_loop().create_future()
            flying.waiting.add(waiter)
            try:
                got = await waiter
            finally:
                flying.waiting.discard(waiter)
                if began and not flying.task.done():
                    self._leave(key, flying)
                    # What this caller does next may be to close what the load is
                    # using, so the load has stopped before it does.
                    await flying.stopped()
            if not isinstance(got, _Again):
                return got, began

    def _leave(self, key: K, left: _Load[T]) -> None:
        """Cancel a load that is not over, when the caller that began it has gone.

        Its key is free at once: a load can take a while to stop, and
        whoever asks meanwhile did nothing to wait for. Nor did those
        waiting already, who are told to ask again.
        """
        left.task.cancel()
        del self._loads[key]
        for waiter in left.waiting:
            if not waiter.done():
                waiter.set_result(_Again())

    def _landed(self, key: K, flown: _Load[T], _: object) -> None:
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
