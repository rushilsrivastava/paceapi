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
    """

    def __init__(self, observers: Sequence[CacheObserver], now: Callable[[], float]) -> None:
        self._observers = tuple(observers)
        self._now = now
        self._logged = -math.inf
        self._failure_logged = -math.inf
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
    ) -> None:
        """Tell the observers that the store, or a serializer, failed, and log it now and then."""
        event = CacheErrorEvent(*about, doing, what, error)
        self._each(lambda observer: observer.on_cache_error(event))
        now = self._now()
        if now - self._failure_logged >= _LOG_EVERY:
            self._failure_logged = now
            say(
                logging.ERROR,
                "The cache's %s failed on %s. A read that fails is a miss, and a change "
                "that fails is raised to its caller. "
                "This is logged at most once every %d seconds while it lasts.",
                what,
                doing,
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
                logging.ERROR,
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
