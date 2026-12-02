"""Writing to the log, so that the log cannot change what happens."""

import contextlib
import logging
import sys
import traceback
from typing import Final

_logger: Final = logging.getLogger("paceapi")


def say(level: int, message: str, *args: object, error: BaseException | None = None) -> None:
    """Write a line to the `paceapi` logger, and let nothing out if it cannot be written.

    `logging` keeps the errors of its own handlers to itself. A handler of
    an app's own can raise from `emit`, and what it raised would come out
    of whatever was being done when the line was written: a limiter would
    take it for its store failing, and count a request a second time in
    its fallback. So the error goes no further. As `logging` does for its
    own handlers, it is printed to standard error unless
    `logging.raiseExceptions` is false.

    Args:
        level: The line's level, such as `logging.WARNING`.
        message: The line, with `%` placeholders.
        *args: What fills the placeholders.
        error: An exception to log with its traceback.
    """
    try:
        # The level above this function: the line is whoever called it's.
        _logger.log(level, message, *args, exc_info=error, stacklevel=2)
    except Exception:  # noqa: BLE001 - see above: the log is what failed
        if logging.raiseExceptions and sys.stderr is not None:
            # As `logging` does for the errors of its own handlers.
            with contextlib.suppress(Exception):
                traceback.print_exc(file=sys.stderr)
