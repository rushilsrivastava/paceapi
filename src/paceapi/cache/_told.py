"""Telling a cache's observers what it did, and logging what fails."""

import logging
import math
from collections.abc import Callable, Sequence
from typing import Final, final

from paceapi._logs import say
from paceapi.cache._locks import About
from paceapi.observe import (
    CacheErrorEvent,
    CacheErrorSource,
    CacheEvent,
    CacheObserver,
    CacheOperation,
    CacheOutcome,
)

_LOG_EVERY: Final = 60.0
"""A store that keeps failing is logged once in this many seconds, and so is an observer."""


@final
class Told:
    """A cache's observers, and the log.

    Observers are called one after another, as the thing happens. One
    that raises is logged and passed over: an observer must never break
    a call. Whatever keeps failing is logged now and then, and not each
    time.

    A failure the cache covered for is logged as a warning: the caller
    has what it asked for. One that fails what was asked is an error.
    """

    def __init__(self, observers: Sequence[CacheObserver], now: Callable[[], float]) -> None:
        self._observers = tuple(observers)
        self._now = now
        self._logged = -math.inf
        # When a failure was last logged: one that was covered for, then one that was raised.
        self._failure_logged = [-math.inf, -math.inf]
        self._refresh_logged = -math.inf

    def did(self, about: About, outcome: CacheOutcome) -> None:
        """Tell the observers what the cache did."""
        event = CacheEvent(*about, outcome)
        self._each(lambda observer: observer.on_cache(event))

    def failed(
        self,
        about: About,
        doing: CacheOperation,
        error: Exception,
        *,
        what: CacheErrorSource = "store",
        raised: bool = False,
    ) -> None:
        """Tell the observers that the store, or a serializer, failed, and log it now and then.

        Args:
            about: What was being read or changed.
            doing: What the cache was doing.
            error: What was raised.
            what: What failed.
            raised: Whether the error is raised to the caller. It is logged
                as well, as an error: a change that is carried through when
                its caller has gone has nobody else to be raised to. A
                failure that is not raised was covered for, and is a
                warning. Each is logged in its own time, so that a warning
                does not keep an error back.
        """
        event = CacheErrorEvent(*about, doing, what, error)
        self._each(lambda observer: observer.on_cache_error(event))
        now = self._now()
        if now - self._failure_logged[raised] >= _LOG_EVERY:
            self._failure_logged[raised] = now
            say(
                logging.ERROR if raised else logging.WARNING,
                "The cache's %s failed on %s. %s "
                "This is logged at most once every %d seconds while it lasts.",
                what,
                doing,
                "A change that fails is raised to its caller."
                if raised
                else "The call went on without it: a read that fails is a miss, and a value "
                "that cannot be kept is handed over and not kept.",
                _LOG_EVERY,
                error=error,
            )

    def not_loaded(
        self, about: About, error: Exception, retry_after: float, what: CacheErrorSource
    ) -> None:
        """Tell the observers that a value could not be loaded again behind, and log it."""
        event = CacheErrorEvent(*about, "refresh", what, error)
        self._each(lambda observer: observer.on_cache_error(event))
        now = self._now()
        if now - self._refresh_logged >= _LOG_EVERY:
            self._refresh_logged = now
            say(
                logging.WARNING,
                "A cached value (namespace %r, entity %r, resource %r) could not be loaded again "
                "behind the one that is running out, which goes on being served until its time "
                "is up. It is not tried again for %d seconds. "
                "This is logged at most once every %d seconds while it lasts.",
                *about,
                retry_after,
                _LOG_EVERY,
                error=error,
            )

    def _each(self, send: Callable[[CacheObserver], None]) -> None:
        for observer in self._observers:
            try:
                send(observer)
            except Exception as error:  # noqa: BLE001 - an observer must never break a call
                now = self._now()
                if now - self._logged >= _LOG_EVERY:
                    self._logged = now
                    say(
                        logging.ERROR,
                        "A cache observer raised; the call carries on without it. "
                        "This is logged at most once every %d seconds.",
                        _LOG_EVERY,
                        error=error,
                    )
