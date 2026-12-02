"""Writing to the log, so that the log cannot change what happens."""

import contextlib
import logging
from typing import Final

_logger: Final = logging.getLogger("paceapi")


def say(level: int, message: str, *args: object, error: BaseException | None = None) -> None:
    """Write a line to the `paceapi` logger, and let nothing out if it cannot be written.

    `logging` keeps the errors of its own handlers to itself. A handler of
    an app's own can raise from `emit`, and what it raised would come out
    of whatever was being done when the line was written: a limiter would
    take it for its store failing, and count a request a second time in
    its fallback. Nothing can be said of a line that could not be written,
    since the log is what failed, so the error is dropped.

    Args:
        level: The line's level, such as `logging.WARNING`.
        message: The line, with `%` placeholders.
        *args: What fills the placeholders.
        error: An exception to log with its traceback.
    """
    with contextlib.suppress(Exception):
        _logger.log(level, message, *args, exc_info=error)
