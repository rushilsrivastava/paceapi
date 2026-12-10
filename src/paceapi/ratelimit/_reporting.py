"""What a limiter writes to the log, and how often.

A failing store or a broken observer fails on every request. Logging each
failure would bury everything else, so each kind of problem is logged at most
once per interval for as long as it lasts.
"""

import logging
import math
from time import monotonic
from typing import Final, final

from paceapi._logs import say

INTERVAL: Final = 60.0
"""The shortest time, in seconds, between two log lines about the same problem."""


@final
class Reporter:
    """Logs store outages, recoveries and observer failures without flooding."""

    def __init__(self) -> None:
        # When each store's outage was last logged, the first's and then the fallback's:
        # for each, one that requests were answered through, then one that stopped them.
        self._outage_logged = [[-math.inf, -math.inf], [-math.inf, -math.inf]]
        self._observer_logged = -math.inf
        self._line_logged = -math.inf
        self._unheard_logged = -math.inf
        self._last_failure: float | None = None

    def store_failed(
        self, error: Exception, *, doing: str, stops: bool, fallback: bool = False
    ) -> None:
        """Record a store failure, logging it if that store's outage has not been logged lately.

        Args:
            error: What the store raised.
            doing: What is happening to requests meanwhile, such as "allowed".
            stops: Whether requests are stopped for it: denied, or out of
                time at the store. That is logged as an error. An outage
                that requests are answered through, allowed or counted by
                the fallback store, is a warning. Each is logged in its own
                time, so that a warning does not keep an error back.
            fallback: Whether it was the fallback store that failed.
        """
        now = monotonic()
        if not fallback:
            self._last_failure = now
        if now - self._outage_logged[fallback][stops] >= INTERVAL:
            self._outage_logged[fallback][stops] = now
            which = (
                "fallback rate-limit store failed as well"
                if fallback
                else "rate-limit store failed"
            )
            say(
                logging.ERROR if stops else logging.WARNING,
                "The %s; requests are being %s. "
                "This is logged at most once every %d seconds while it lasts.",
                which,
                doing,
                INTERVAL,
                error=error,
            )

    def waited_in_line(self, waited: float, allowed: float | None) -> None:
        """Record a long wait in line for a store, logging it unless one was logged lately.

        Args:
            waited: How many seconds a request waited for its turn at the store.
            allowed: How many seconds a call to the store may take. `None`
                for a request whose own deadline passed in line, or as it
                reached the front, before the store had time to answer it.
        """
        now = monotonic()
        if now - self._line_logged < INTERVAL:
            return
        self._line_logged = now
        if allowed is None:
            say(
                logging.WARNING,
                "A request's deadline passed after %.2f seconds in line for the rate-limit "
                "store, before the store had time to answer it. More requests are coming "
                "than the store answers in the time they have. One that runs out of time "
                "in line is stopped before it is counted. This is logged at most once "
                "every %d seconds.",
                waited,
                INTERVAL,
            )
        else:
            say(
                logging.WARNING,
                "A request waited %.2f seconds in line for the rate-limit store, longer than "
                "a call to it may take (store_timeout=%g). The store is answering, and more "
                "slowly than requests come. Each waits for its turn and is counted when it "
                "comes, so that no burst gets past a limit by being large: give requests a "
                "deadline to bound the wait. This is logged at most once every %d seconds.",
                waited,
                allowed,
                INTERVAL,
            )

    def store_worked(self) -> None:
        """Record that the first store worked, logging a recovery once it has stayed up."""
        if self._last_failure is not None and monotonic() - self._last_failure >= INTERVAL:
            self._last_failure = None
            self._outage_logged = [[-math.inf, -math.inf], [-math.inf, -math.inf]]
            say(logging.INFO, "The rate-limit store has recovered.")

    def unheard(self, error: Exception) -> None:
        """Record a failure that reached nobody, logging it unless one was logged lately.

        A cost counted for work already done is carried through when whoever
        asked for it goes away. If the store then fails under
        `on_store_error="raise"`, there is nobody left to raise that to.

        Args:
            error: What the store raised.
        """
        now = monotonic()
        if now - self._unheard_logged >= INTERVAL:
            self._unheard_logged = now
            say(
                logging.ERROR,
                "A cost for work already done could not be counted, because the rate-limit "
                "store failed, and whoever asked had gone, so the error was raised to nobody. "
                "This is logged at most once every %d seconds.",
                INTERVAL,
                error=error,
            )

    def observer_failed(self, error: Exception) -> None:
        """Record that an observer raised, logging it unless one was logged lately.

        Args:
            error: What the observer raised.
        """
        now = monotonic()
        if now - self._observer_logged >= INTERVAL:
            self._observer_logged = now
            say(
                logging.ERROR,
                "An observer raised; the request carries on without it. "
                "This is logged at most once every %d seconds.",
                INTERVAL,
                error=error,
            )
