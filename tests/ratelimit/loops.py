"""An event loop whose clock a test moves by hand, to time things exactly."""

import asyncio
import contextvars
from collections.abc import Callable, Coroutine


class Stepped(asyncio.SelectorEventLoop):
    """An event loop whose clock stands still until a test moves it.

    `early` makes every timer run that many seconds before it is due. Real
    loops do this: one with a coarse clock runs whatever falls due within its
    next step, and uvloop runs a timer of under half a millisecond at once.
    """

    def __init__(self, early: float = 0.0) -> None:
        super().__init__()
        self.now = 100.0
        self.early = early

    def time(self) -> float:
        return self.now

    def call_at[*Ts](
        self,
        when: float,
        callback: Callable[[*Ts], object],
        *args: *Ts,
        context: contextvars.Context | None = None,
    ) -> asyncio.TimerHandle:
        return super().call_at(when - self.early, callback, *args, context=context)


def run(
    scenario: Callable[[Stepped], Coroutine[object, object, None]], *, early: float = 0.0
) -> None:
    """Run a scenario on a loop of its own, and hand it the loop to move the clock with."""
    loop = Stepped(early)
    try:
        loop.run_until_complete(scenario(loop))
    finally:
        loop.close()


async def turns(count: int = 5) -> None:
    """Let the loop come round a few times, without any time passing."""
    for _ in range(count):
        await asyncio.sleep(0)
