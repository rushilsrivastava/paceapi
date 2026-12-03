"""Deadlines: a bound on how long an endpoint may run."""

import math
from collections.abc import Callable, Coroutine, Generator
from contextlib import contextmanager
from typing import Final, final


@final
class Deadline:
    """Bound how long an endpoint may run.

    ```python
    quick = Deadline(5)


    @app.get("/reports/{month}")
    @quick.enforced()
    async def report(month: str) -> Report: ...
    ```

    An endpoint that is still running when the deadline expires is
    cancelled, and the caller receives `504`. Without a deadline, work
    continues for a caller that has given up, and the resources that work
    holds, such as a database connection or a slot in a
    [`ConcurrencyLimit`][paceapi.traffic.concurrency.ConcurrencyLimit],
    stay held with no caller left to serve.

    Args:
        seconds: How many seconds an endpoint may run.
        enabled: Whether the deadline is enforced. It can be changed at
            any time with `deadline.enabled = False`.

    Raises:
        TypeError: If an option has the wrong type.
        ValueError: If `seconds` is not positive and finite.

    Attributes:
        seconds: How many seconds an endpoint may run.
    """

    def __init__(self, seconds: float, *, enabled: bool = True) -> None:
        self.seconds: Final = _seconds(seconds)
        self._on = _yes_or_no(enabled)
        self._blocks = 0

    def __repr__(self) -> str:
        return f"Deadline({self.seconds:g})"

    @property
    def enabled(self) -> bool:
        """Whether the deadline is currently enforced.

        False while the deadline is switched off, and inside a
        [`disabled`][paceapi.traffic.deadline.Deadline.disabled] block.
        Setting it inside such a block takes effect when the block exits.
        """
        return self._on and not self._blocks

    @enabled.setter
    def enabled(self, enabled: bool) -> None:
        self._on = _yes_or_no(enabled)

    @contextmanager
    def disabled(self) -> Generator[None, None, None]:
        """Disable the deadline for the duration of a `with` block.

        Intended for tests that do not exercise the deadline, and for
        stepping through an endpoint in a debugger. The deadline is
        disabled for every task in the process, not only for the one that opened
        the block. Blocks can be nested and can overlap. The deadline is
        enforced again when the last block exits, if it was enabled
        before.
        """
        self._blocks += 1
        try:
            yield
        finally:
            self._blocks -= 1

    def enforced[**P, T](
        self,
    ) -> Callable[
        [Callable[P, Coroutine[object, object, T]]], Callable[P, Coroutine[object, object, T]]
    ]:
        """Enforce the deadline on an endpoint.

        Place it on the endpoint itself, below the route decorator. The
        timer runs from when the endpoint is called until it returns. An
        endpoint that has not returned by the deadline is cancelled, and a
        [`DeadlineExceeded`][paceapi.traffic.exceeded.DeadlineExceeded],
        an HTTP 504, is raised instead.

        A deadline has three limitations:

        - **Uncancellable endpoints:** An endpoint that catches the
          cancellation and continues returns its own response, late. So
          does one that blocks the event loop until the deadline has
          passed and returns without awaiting anything: it was never
          cancelled, and its work is complete. Work an endpoint shields
          continues after the 504 has been sent.
        - **Streamed responses:** An endpoint that returns a streaming
          response before the deadline has met it, however long the
          stream then takes.
        - **Threads:** A thread cannot be cancelled. A sync `def` endpoint
          runs in one, and is rejected at decoration time. Work that an
          async endpoint offloads to a thread likewise continues after
          the 504.

        Returns:
            A decorator for an async endpoint.

        Raises:
            TypeError: At decoration time, if the endpoint is not async,
                is a generator function, or is a WebSocket endpoint. An
                async wrapper around a sync function is rejected as well,
                whether the wrapper is a decorator's or a
                `functools.partial`, because it may run that function in a
                thread.
        """
        from paceapi.integrations import _deadline  # noqa: PLC0415 - only this needs the web

        return _deadline.enforced(self)


def _seconds(value: object) -> float:
    described = f"seconds must be a number of seconds, more than zero and finite; got {value!r}."
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(described)
    if not (value > 0 and math.isfinite(value)):
        raise ValueError(described)
    return float(value)


def _yes_or_no(value: object) -> bool:
    if not isinstance(value, bool):
        msg = f"enabled must be True or False; got {value!r}."
        raise TypeError(msg)
    return value
