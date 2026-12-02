"""Work that is carried to its end, whoever stops waiting for it."""

import asyncio
from collections.abc import Callable, Coroutine
from typing import final


@final
class Behind:
    """Keeps hold of what must not be left half done when its caller goes away.

    A task that nothing holds can be collected while it runs. What is
    begun here is held until it is done.

    Args:
        unheard: Told what the work raised when whoever asked for it had
            gone by then, so that the error reached nobody.
    """

    def __init__(self, unheard: Callable[[Exception], None]) -> None:
        # Held as what they are, whatever each is to answer with.
        self._running: set[object] = set()
        self._unheard = unheard

    async def finish[T](self, work: Coroutine[object, object, T]) -> T:
        """Do something to the end, even if whoever asked for it is cancelled meanwhile.

        A caller that is cancelled stops waiting, and the work goes on.

        Raises:
            Exception: Whatever the work raised, if the caller is still
                there to be told.
        """

        async def to_the_end() -> T | _Failed:
            # An error is handed back, not raised: with its caller gone there would
            # be nobody to raise it to, and asyncio reports a task that fails unheard.
            try:
                return await work
            except Exception as error:  # noqa: BLE001 - raised again below, by whoever waited
                return _Failed(error)

        def unheard(finished: asyncio.Future[T | _Failed]) -> None:
            # Not if the work itself was cancelled, as it is when its loop is closing.
            done = None if finished.cancelled() else finished.result()
            if isinstance(done, _Failed):
                self._unheard(done.error)

        task = asyncio.ensure_future(to_the_end())
        self._running.add(task)
        task.add_done_callback(self._running.discard)
        try:
            done = await asyncio.shield(task)
        except asyncio.CancelledError:
            # Whoever asked has gone. If the work fails from here on there is nobody
            # to raise that to, and it is said instead of being lost.
            task.add_done_callback(unheard)
            raise
        if isinstance(done, _Failed):
            raise done.error
        return done


@final
class _Failed:
    """What a piece of work raised, to be raised again by whoever waited for it."""

    __slots__ = ("error",)

    def __init__(self, error: Exception) -> None:
        self.error = error
