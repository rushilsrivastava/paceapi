"""Turning away what matters least when there is more to do than can be done."""

import math
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from typing import Final, cast, final

from paceapi.traffic._lag import Lag
from paceapi.traffic.concurrency import Slot


@final
class LoadShedder:
    """Turn away the requests that matter least while a process has too much to do.

    ```python
    shedder = LoadShedder({"anonymous": 0.5, "free": 0.8}, max_in_flight=200, max_lag=0.25)

    place = shedder.admit("anonymous")
    if place is None:
        # Turned away: the process is at half of what it can do, or more.
        raise Overloaded(shedder)
    try:
        ...  # the work
    finally:
        place.release()
    ```

    Load is one number. It is the requests in flight as a share of
    `max_in_flight`, or how late the event loop is running as a share of
    `max_lag`,
    whichever is the greater. Each class is turned away once load reaches
    its share: above, the anonymous at half, those on the free plan at
    four fifths. A request of a class that is not named is never turned
    away by this, so the ones that matter most are still answered when the
    rest are not.

    A [`ConcurrencyLimit`][paceapi.traffic.concurrency.ConcurrencyLimit]
    protects one thing with only so much room, and treats every request
    alike. This protects the process, and chooses.

    The count and the lag are this process's own.

    Args:
        priorities: The classes that can be turned away, and the share of load
            at which each is: more than 0, and no more than 1.
        max_in_flight: How many requests in flight is all the process can do.
        max_lag: How many seconds late the event loop runs when the process has
            all it can do. It is measured only while requests come, and
            not at all without this. A healthy loop reads a few
            milliseconds, so less than about a hundredth of a second here
            is noise. It takes a loop that runs without pause, as a
            server's does: under an adapter that runs the loop one
            request at a time, the time between requests reads as lag,
            and `max_in_flight` is the measure to give.
        retry_after: How many seconds a request that was turned away is
            told to wait before it tries again.
        enabled: Whether to turn anything away. When false every request
            is admitted, and nothing is counted. It can be changed at any
            time, as `shedder.enabled = False`.

    Raises:
        TypeError: If an option is of the wrong kind, or neither
            `max_in_flight` nor `max_lag` is given.
        ValueError: If `priorities` names nothing, a share is not more than 0
            and no more than 1, `max_in_flight` is less than 1, or a time is
            not more than zero and finite.

    Attributes:
        retry_after: How many seconds a request that was turned away is
            told to wait.
    """

    def __init__(
        self,
        priorities: Mapping[str, float],
        *,
        max_in_flight: int | None = None,
        max_lag: float | None = None,
        retry_after: float = 1.0,
        enabled: bool = True,
    ) -> None:
        self._shares = _shares(priorities)
        self._full = None if max_in_flight is None else _at_least_one(max_in_flight)
        self._late = None if max_lag is None else _seconds("max_lag", max_lag)
        if self._full is None and self._late is None:
            msg = (
                "Give max_in_flight, max_lag or both: with neither there is nothing to tell "
                "load by."
            )
            raise TypeError(msg)
        self.retry_after: Final = _seconds("retry_after", retry_after)
        self._lag = None if self._late is None else Lag()
        self._on = _yes_or_no(enabled)
        self._blocks = 0
        self._in_flight = 0

    def __repr__(self) -> str:
        full = "" if self._full is None else f", max_in_flight={self._full}"
        late = "" if self._late is None else f", max_lag={self._late:g}"
        return f"LoadShedder({self._shares!r}{full}{late})"

    @property
    def in_flight(self) -> int:
        """How many requests that were admitted are still in flight."""
        return self._in_flight

    @property
    def load(self) -> float:
        """How much of what it can do the process is doing: 1.0 is all of it.

        It can be more, when more is in flight than `max_in_flight` says the
        process can do. It can be read from another thread, as whatever
        gathers numbers for a metric reads it: the lag is then what the
        event loop last measured.
        """
        by_count = 0.0 if self._full is None else self._in_flight / self._full
        by_lag = 0.0 if self._lag is None or self._late is None else self._lag.read() / self._late
        return max(by_count, by_lag)

    @property
    def enabled(self) -> bool:
        """Whether anything is turned away at this moment.

        False while it is switched off, and inside a
        [`disabled`][paceapi.traffic.shed.LoadShedder.disabled] block.
        Setting it inside such a block takes effect when the block is over.
        """
        return self._on and not self._blocks

    @enabled.setter
    def enabled(self, enabled: bool) -> None:
        self._on = _yes_or_no(enabled)

    @contextmanager
    def disabled(self) -> Generator[None, None, None]:
        """Switch shedding off for the length of a `with` block.

        Meant for tests that are not about it. It is off for the whole
        process, and not only for the task that opened the block. Blocks
        can be nested and can overlap.
        """
        self._blocks += 1
        try:
            yield
        finally:
            self._blocks -= 1

    def admit(self, priority: str | None = None) -> Slot | None:
        """Admit a request, unless its class is being turned away.

        Args:
            priority: The request's class. One that is not named in
                `priorities`, `None` among them, is always admitted.

        Returns:
            The request's place among those in flight, to let go when the
            work is done, or `None` if it is turned away.

        Raises:
            TypeError: If the class is neither text nor `None`.
        """
        if priority is not None and not isinstance(cast("object", priority), str):
            msg = f"A class must be text or None; got {priority!r}."
            raise TypeError(msg)
        if not self.enabled:
            return Slot(None)  # holds nothing, and letting it go frees nothing
        # Read for every request, whatever its class: the lag is measured while
        # anyone asks, and requests that are never turned away are requests too.
        load = self.load
        share = None if priority is None else self._shares.get(priority)
        if share is not None and load >= share:
            return None
        self._in_flight += 1
        return Slot(self._over)

    def _over(self) -> None:
        self._in_flight -= 1


def _shares(priorities: object) -> dict[str, float]:
    described = (
        "priorities must be a mapping of a class's name to the share of load at which it is "
        f"turned away, more than 0 and no more than 1; got {priorities!r}."
    )
    if not isinstance(priorities, Mapping):
        raise TypeError(described)
    given = cast("Mapping[object, object]", priorities)
    if not given:
        msg = "priorities must name at least one class that can be turned away."
        raise ValueError(msg)
    shares: dict[str, float] = {}
    for name, share in given.items():
        if not isinstance(name, str):
            raise TypeError(described)
        if isinstance(share, bool) or not isinstance(share, (int, float)):
            raise TypeError(described)
        if not 0 < share <= 1:
            raise ValueError(described)
        shares[name] = float(share)
    return shares


def _at_least_one(value: object) -> int:
    described = f"max_in_flight must be a whole number, at least 1; got {value!r}."
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(described)
    if value < 1:
        raise ValueError(described)
    return value


def _seconds(name: str, value: object) -> float:
    described = f"{name} must be a number of seconds, more than zero and finite; got {value!r}."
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
