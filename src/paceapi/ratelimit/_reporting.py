"""What a limiter writes to the log, and how often.

A failing store or a broken observer fails on every request. Logging each
failure would bury everything else, so each kind of problem is logged at most
once per interval for as long as it lasts.
"""

import logging
import math
from time import monotonic
from typing import Final, final

_logger = logging.getLogger("paceapi")

INTERVAL: Final = 60.0
"""The shortest time, in seconds, between two log lines about the same problem."""


@final
class Reporter:
    """Logs store outages, recoveries and observer failures without flooding."""

    def __init__(self) -> None:
        self._outage_logged = -math.inf
        self._observer_logged = -math.inf
        self._last_failure: float | None = None

    def store_failed(self, error: Exception, *, doing: str) -> None:
        """Record a store failure, logging it if this outage has not been logged lately.

        Args:
            error: What the store raised.
            doing: What is happening to requests meanwhile: "allowed" or "denied".
        """
        now = monotonic()
        self._last_failure = now
        if now - self._outage_logged >= INTERVAL:
            self._outage_logged = now
            _logger.error(
                "The rate-limit store failed; requests are being %s. "
                "This is logged at most once every %d seconds while it lasts.",
                doing,
                INTERVAL,
                exc_info=error,
            )

    def store_worked(self) -> None:
        """Record a store success, logging a recovery once the store has stayed up."""
        if self._last_failure is not None and monotonic() - self._last_failure >= INTERVAL:
            self._last_failure = None
            self._outage_logged = -math.inf
            _logger.info("The rate-limit store has recovered.")

    def observer_failed(self, error: Exception) -> None:
        """Record that an observer raised, logging it unless one was logged lately.

        Args:
            error: What the observer raised.
        """
        now = monotonic()
        if now - self._observer_logged >= INTERVAL:
            self._observer_logged = now
            _logger.error(
                "An observer raised; the request carries on without it. "
                "This is logged at most once every %d seconds.",
                INTERVAL,
                exc_info=error,
            )
