"""So long to answer, and no longer."""

import math
from collections.abc import Callable, Coroutine, Generator
from contextlib import contextmanager
from typing import Final, final


@final
class Deadline:
    """Give an endpoint only so long to answer.

    ```python
    quick = Deadline(5)


    @app.get("/reports/{month}")
    @quick.enforced()
    async def report(month: str) -> Report: ...
    ```

    An endpoint that is still at work when its time is up is cancelled,
    and its caller is answered 504. Without one, a caller who has given
    up is still being worked for, and whatever that work holds, a database
    connection or a place in a
    [`ConcurrencyLimit`][paceapi.traffic.concurrency.ConcurrencyLimit], is
    held for nobody.

    Args:
        seconds: How long an endpoint has.
        enabled: Whether to enforce it at all.

    Raises:
        TypeError: If an option is of the wrong kind.
        ValueError: If `seconds` is not more than zero and finite.

    Attributes:
        seconds: How long an endpoint has.
        enabled: Whether the deadline is enforced. It can be changed at
            any time.
    """

    def __init__(self, seconds: float, *, enabled: bool = True) -> None:
        self.seconds: Final = _seconds(seconds)
        self.enabled: bool = _yes_or_no(enabled)

    def __repr__(self) -> str:
        return f"Deadline({self.seconds:g})"

    @contextmanager
    def disabled(self) -> Generator[None, None, None]:
        """Switch the deadline off for the length of a `with` block.

        Meant for tests that are not about it, and for stepping through an
        endpoint in a debugger. The earlier setting is restored afterwards,
        even if the block raises.
        """
        before = self.enabled
        self.enabled = False
        try:
            yield
        finally:
            self.enabled = before

    def enforced[**P, T](
        self,
    ) -> Callable[
        [Callable[P, Coroutine[object, object, T]]], Callable[P, Coroutine[object, object, T]]
    ]:
        """Hold an endpoint to the deadline.

        It goes on the endpoint itself, under the route decorator. The
        time runs from when the endpoint is called to when it returns. An
        endpoint that has not returned by then is cancelled, and a
        [`DeadlineExceeded`][paceapi.traffic.exceeded.DeadlineExceeded],
        an HTTP 504, is raised in its place.

        Three things a deadline cannot do:

        - **Stop an endpoint that will not be stopped.** One that catches
          the cancellation and carries on answers late, as itself. Work
          it shields goes on after the 504 has been sent.
        - **Cut a response short.** An endpoint that returns a streamed
          response in time has met its deadline, however long the stream
          then takes.
        - **Stop a thread.** An endpoint that is not `async` runs in one,
          and is refused when it is decorated.

        Returns:
            A decorator for an async endpoint.

        Raises:
            TypeError: When the endpoint is decorated, if it is not async,
                yields its response, or is a WebSocket endpoint.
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
