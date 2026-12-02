"""Work that is carried to its end, whoever stops waiting for it."""

import asyncio
from collections.abc import Coroutine
from typing import final


@final
class Behind:
    """Keeps hold of what must not be left half done when its caller goes away.

    A task that nothing holds can be collected while it runs. What is
    begun here is held until it is done.
    """

    def __init__(self) -> None:
        # Held as what they are, whatever each is to answer with.
        self._running: set[object] = set()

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

        task = asyncio.ensure_future(to_the_end())
        self._running.add(task)
        task.add_done_callback(self._running.discard)
        done = await asyncio.shield(task)
        if isinstance(done, _Failed):
            raise done.error
        return done


@final
class _Failed:
    """What a piece of work raised, to be raised again by whoever waited for it."""

    __slots__ = ("error",)

    def __init__(self, error: Exception) -> None:
        self.error = error
