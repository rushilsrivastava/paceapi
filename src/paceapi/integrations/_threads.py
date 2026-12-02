"""A place held while an endpoint that is not async does its work in a thread."""

import asyncio
import threading
from collections.abc import Callable, Mapping
from typing import Final, final

from starlette.concurrency import run_in_threadpool


@final
class Working:
    """Whose a place is while a thread works: the request's, and then the thread's.

    Stopping a request does not stop a thread. Let go when its request was
    stopped, a place would go to the next request while the work it was
    taken for went on, and a limit of two would have any number at work.
    So the place is let go by whichever is last: the request, when it
    stops waiting, or the thread, when it is done.
    """

    def __init__(self, let_go: Callable[[], None], loop: asyncio.AbstractEventLoop) -> None:
        self._let_go: Final = let_go
        self._loop: Final = loop
        # The thread and the loop both ask and both answer.
        self._lock: Final = threading.Lock()
        self._at_work = False
        # Set from the loop, and read by the thread as well.
        self._left: Final = threading.Event()

    def run(
        self,
        endpoint: Callable[..., object],
        args: tuple[object, ...],
        kwargs: Mapping[str, object],
    ) -> object:
        """In the thread: do the work, unless the request it was for has already gone."""
        with self._lock:
            if self._left.is_set():
                return None
            self._at_work = True
        try:
            return endpoint(*args, **kwargs)
        finally:
            with self._lock:
                self._at_work = False
                gone = self._left.is_set()
            if gone:
                # A place is the loop's to let go: someone may be waiting there for it.
                try:
                    self._loop.call_soon_threadsafe(self._let_go)
                except RuntimeError:
                    # The loop has closed, as one that served a single request has. Nobody
                    # waits on it any more, and left held the place would be lost for good.
                    self._let_go()

    def leave(self) -> None:
        """On the loop, when the request stops waiting for the thread, or the work failed."""
        with self._lock:
            at_work = self._at_work
            self._left.set()
        if not at_work:
            # Not begun, and never to be; or over already.
            self._let_go()


async def in_a_thread(
    endpoint: Callable[..., object],
    args: tuple[object, ...],
    kwargs: Mapping[str, object],
    let_go: Callable[[], None],
) -> object:
    """Run an endpoint in a thread, as FastAPI would, for a request that holds a place.

    If the endpoint returns, the place is still held, and is the caller's to
    let go. If it does not, the place is let go here: at once, or when the
    thread is done if the request stopped waiting first.
    """
    working = Working(let_go, asyncio.get_running_loop())
    try:
        return await run_in_threadpool(working.run, endpoint, args, kwargs)
    except BaseException:
        working.leave()
        raise
